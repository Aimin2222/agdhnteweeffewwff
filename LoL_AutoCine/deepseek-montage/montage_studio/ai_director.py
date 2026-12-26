"""AI director: the AI decides ALL presentation (fix99/fix101).

fix99/fix101 design (Aimin): the local AI is the director.  It
interprets the measured music analysis (BPM/beats/downbeats/
energy), decides the music segment, which kills in which order,
the edit plan (per-shot cut length, pre-kill lead-in, which beat
the cut/kill lands on, transitions), the output composition
(fades, BGM/game balance, multiangle source choice) and per
shot the camera, effects, colour, slow/fast ramps and
skillshot emphasis.  The program only measures (music analysis
calculation, filming, HUD hide, tracking), executes the AI
edit/output plan, and clamps every AI value to safe bounds.
Rule-based selection remains ONLY as a fallback when the AI is
disabled/unreachable/returns an unusable plan.
"""
# fix98: AI decides per-shot camera preset / yaw angle / pitch /
# distance / tracking target; program clamps to safe bounds
# (yaw offset +-30deg, pitch 25-65deg fix115, dist mult 0.75-1.35,
# angular rate 2.5deg/s, distance floor 950, HUD always hidden).
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from .model_gate import MODEL_LOCK
except ImportError:  # direct script execution / partial vendoring
    import threading
    MODEL_LOCK = threading.RLock()

try:
    from .constants import (
        BLOOM_CAP, BGM_VOLUME_RANGE, CINEMA_BAR_DEFAULT,
        CINEMA_BAR_MAX, CONTRAST_RANGE, DISTANCE_MULT_RANGE,
        FLASH_CAP, GAME_VOLUME_RANGE, PITCH_MAX_DEG,
        PITCH_MIN_DEG, PUSH_DEFAULT_DURATION_S,
        PUSH_DERIVED_RATE, PUSH_DURATION_RANGE,
        PUSH_RATE_RANGE, SATURATION_APPLY_RANGE,
        SATURATION_BASE_RANGE, SHAKE_CAP,
        SHOT_DURATION_MIN_S, SPEED_FAST_RANGE,
        SPEED_SLOW_RANGE, VALID_TRANSITIONS,
        VALID_TRANSITION_MASKS, XFADE_DURATION)
except ImportError:  # direct script execution
    from constants import (  # noqa: F401
        BLOOM_CAP, BGM_VOLUME_RANGE, CINEMA_BAR_DEFAULT,
        CINEMA_BAR_MAX, CONTRAST_RANGE, DISTANCE_MULT_RANGE,
        FLASH_CAP, GAME_VOLUME_RANGE, PITCH_MAX_DEG,
        PITCH_MIN_DEG, PUSH_DEFAULT_DURATION_S,
        PUSH_DERIVED_RATE, PUSH_DURATION_RANGE,
        PUSH_RATE_RANGE, SATURATION_APPLY_RANGE,
        SATURATION_BASE_RANGE, SHAKE_CAP,
        SHOT_DURATION_MIN_S, SPEED_FAST_RANGE,
        SPEED_SLOW_RANGE, VALID_TRANSITIONS,
        VALID_TRANSITION_MASKS, XFADE_DURATION)


def _env_int(name, default, lo, hi):
    """Int env var that can never crash import (bad/empty value)
    and is clamped so urlopen never gets a non-positive timeout."""
    try:
        value = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


AI_DIRECTOR_ENABLED = os.environ.get(
    "MONTAGE_AI_DIRECTOR", "1").strip().lower() not in (
        "0", "false", "no", "off")
AI_MODEL = os.environ.get(
    "MONTAGE_AI_MODEL", "").strip() or "qwen3-janetto-text-v2:latest"
OLLAMA_URL = (os.environ.get(
    "MONTAGE_OLLAMA_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:11434")
# fix104: montage_6実測。45秒ではコールドロード+長大マスター
# プロンプト生成に足りず AI-MASTER/AI director/critic が連鎖
# timeout し、演出が全部ルールfallbackになった (Aimin指摘
# 「ほんとにAIにやらせてるんよね」)。既定240秒 (旧150秒表記を修正)。
AI_TIMEOUT = _env_int("MONTAGE_AI_TIMEOUT", 240, 1, 3600)


def _finite(value, default):
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a huge int literal (10**400) in JSON
        # config / AI output must not crash the whole plan.
        return default
    return value if math.isfinite(value) else default


def _is_number(value):
    if not isinstance(value, (int, float)) \
            or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _safe_progress(progress):
    """progress sink that can never break production.

    The default print() can raise UnicodeEncodeError on a
    cp932 console (Japanese log lines) or BrokenPipeError;
    a logging failure must not discard the AI result."""
    if not callable(progress):
        progress = print
    def emit(message):
        try:
            progress(message)
        except Exception:
            pass
    return emit


_EXCEPT_LOG_SEEN = set()


def _except_log(tag, exc, once=False):
    """cleanup-C: a swallowed failure that can change AI
    material / cache reuse (full re-ask) / model residency
    is named, never silent.  Fallback behaviour unchanged;
    only the cause becomes visible."""
    if once:
        if tag in _EXCEPT_LOG_SEEN:
            return
        _EXCEPT_LOG_SEEN.add(tag)
    try:
        print(f"  [EXCEPT-LOG] {tag}: "
              f"{type(exc).__name__}: {exc}", flush=True)
    except Exception:
        pass

VALID_TIERS = ("quiet", "medium", "hot")
# fix160: haze = brighter/paler/white-haze base candidate
# (janetto latest-30 material). Candidate only: the AI
# may ignore it; program never selects a LUT.
VALID_LUTS = ("warm", "greencut", "sun", "haze")
# fix116: VALID_TRANSITIONS lives in constants.py
# (single source; xfade list derives from it).
VALID_CAMERA_STYLES = ("orbit", "push_in", "pull_out", "crane")
VALID_VIGNETTES = ("PI/6", "PI/5", "PI/4", "PI/3")
VALID_SS_COLORS = ("gold", "violet", "cyan", "orange", "red")
# fix114: when the skillshot emphasis fires is an AI call.
VALID_SS_TIMINGS = ("pre_kill", "kill", "post_kill")
VALID_TRACK_TARGETS = ("protagonist", "victim", "midpoint")
# fix101: AI edit/output plan vocabulary (program clamps+executes)
VALID_CUT_ON = ("downbeat", "beat", "energy_peak", "free")
VALID_KILL_ON = ("downbeat", "beat", "free")
VALID_SOURCES = ("recording", "replay", "auto")
# fix119: kill effects beyond the bright family (montage_15
# used only bloom/flash/zoom_punch/none, bright_ratio ~0.75).
# All executable in one_click._render_shot_base; invert/mono
# carry >=100ms envelopes there.
VALID_KILL_EFFECTS = ("flash", "ca_pulse", "bloom_burst",
                      "zoom_punch", "lens_barrel",
                      "lens_pincushion", "edge_pop",
                      "monochrome_flash", "color_invert",
                      "light_streak", "afterimage",
                      "radial_blur", "perspective_tilt",
                      "rotate_tilt", "none")
VALID_BEAT_EFFECTS = ("none", "camera_pulse", "effect_pulse",
                      "both")
VALID_CAMERA_MODES = ("preset", "preset_sequence", "free")
VALID_MOTION_BLUR = ("none", "low", "medium", "strong")
VALID_SFX_DUCKING = ("none", "low", "medium", "strong")
VALID_EASINGS = ("linear", "ease_in", "ease_out", "ease_in_out",
                 "smoothstep")
# fix116: categorical bands force the 4B off the centre value
# (montage_13: dist 1.14-1.29 only, close side never chosen).
# The AI still outputs the numeric value inside its band; the
# band is its stated intent, not a program-fixed value.
VALID_DISTANCE_BANDS = ("close", "mid", "far")
VALID_PITCH_BANDS = ("low", "mid", "high")
VALID_HEIGHT_TRANSITIONS = ("none", "rising", "falling")
# fix218 (Aimin): scene-transition stop feeling is masked
# by an AI-judged effect per boundary; zoom endpoint is
# synced to the approach end (Lee Sin Q dash), not fixed
# at the kill; merihari (static -> fast push -> hold/pull)
# and zoom type are AI judgments per scene, never a flat
# program profile.  Missing/invalid/out-of-range values
# are named correction problems (re-ask, then stop);
# the program supplies no default and clamps/merges none
# of these fields.  Variety is a re-question target only,
# then WARN-accept of the AI judgment.
# VALID_TRANSITION_MASKS: constants.py (single source).
VALID_ZOOM_TYPES = (
    "approach_push", "snap_cut", "slow_push",
    "pull_back_reveal", "orbit_zoom", "dolly_zoom",
    "static_hold", "pull_then_push")
VALID_ZOOM_ENDPOINT_TIMINGS = (
    "approach_end", "kill", "post_kill", "beat")
VALID_MERIHARI_PROFILES = (
    "static_push_hold", "static_push_pull",
    "push_hold_pull", "continuous_push", "hold_only")
# fix218 zoom technique catalog ids: naming one executes
# through zoom_type (render zoom envelope); a named id
# that disagrees with zoom_type is a named correction,
# never program-merged.
TECHNIQUE_ZOOM_TYPE = {
    "zoom_approach_push": "approach_push",
    "zoom_snap_cut": "snap_cut",
    "zoom_slow_push": "slow_push",
    "zoom_pull_back_reveal": "pull_back_reveal",
    "zoom_orbit": "orbit_zoom",
    "zoom_dolly": "dolly_zoom",
    "zoom_static_hold": "static_hold",
    "zoom_pull_then_push": "pull_then_push",
}
FIX218_NUM_RANGES = {
    "transition_mask_seconds": (0.0, 0.60),
    "transition_mask_strength": (0.0, 1.0),
    "zoom_endpoint_offset_s": (-1.5, 1.5),
    "zoom_peak_pct": (0.0, 30.0),
    "merihari_hold_before_s": (0.0, 2.0),
    "merihari_push_seconds": (0.10, 2.5),
    "merihari_hold_after_s": (0.0, 2.0),
    "merihari_pull_seconds": (0.0, 2.5),
    "merihari_strength": (0.0, 1.0),
}
FIX218_GUIDANCE = (
    "- fix218遷移/ズーム/メリハリ（場面ごとに判断、毎回同じに"
    "しない）: transition_mask=境界の止まり感を隠す効果"
    "（none/flash_mask/dark_mask/blur_mask/zoom_mask/"
    "whip_mask/glitch_mask/motion_blur_mask、seconds0-0.60・"
    "strength0-1、none以外は両方>=0.05）。zoom_type="
    "approach_push（接近同期の速い寄り）/snap_cut（瞬間カット）"
    "/slow_push/pull_back_reveal（引いて全体）/orbit_zoom/"
    "dolly_zoom/static_hold/pull_then_push（zoom_* idは"
    "zoom_typeと一致）。zoom_endpoint_timing=到達点"
    "（approach_end=接近終了、例リー・シンQ突進終了の瞬間に"
    "寄り切る/kill/post_kill/beat）、offset_sはキル基準"
    "（approach_end-1.5〜0、kill±0.15、post_kill0〜1.5、"
    "beat±1.5）、zoom_peak_pct0-30。merihari_profile="
    "static_push_hold/static_push_pull/push_hold_pull/"
    "continuous_push/hold_only、hold_before0-2、"
    "push_seconds0.10-2.5（snap_cut<=0.40、slow_push>=0.80）、"
    "hold_after0-2、pull_seconds0-2.5（pull系は>0）、"
    "strength0-1。static系はhold_before>=0.15、"
    "continuous_pushはhold_before<=0.20。none時は"
    "seconds/strength=0。出力例の数値は条件付きで、選んだ"
    "type/profileに合わせて変えること（offset例0.0は全"
    "timingで有効範囲内）。静→速い寄り→保持/引きを場面で"
    "変える")
def _fix218_schema(indent):
    i = indent
    return "\n".join([
        f'{i}"transition_mask": "none|flash_mask|dark_mask|'
        'blur_mask|zoom_mask|whip_mask|glitch_mask|'
        'motion_blur_mask",',
        f'{i}"transition_mask_seconds": 0.25, '
        '"transition_mask_strength": 0.6,',
        f'{i}"zoom_type": "approach_push|snap_cut|slow_push|'
        'pull_back_reveal|orbit_zoom|dolly_zoom|static_hold|'
        'pull_then_push",',
        f'{i}"zoom_endpoint_timing": '
        '"approach_end|kill|post_kill|beat", '
        '"zoom_endpoint_offset_s": 0.0, "zoom_peak_pct": 14,',
        f'{i}"merihari_profile": "static_push_hold|'
        'static_push_pull|push_hold_pull|continuous_push|'
        'hold_only",',
        f'{i}"merihari_hold_before_s": 0.2, '
        '"merihari_push_seconds": 0.5, '
        '"merihari_hold_after_s": 0.4,',
        f'{i}"merihari_pull_seconds": 0.8, '
        '"merihari_strength": 0.7,',
    ])
# fix116 technique ids (DeepSeek catalog design, verified
# against executable fields; each maps to a real field below)
VALID_TECHNIQUES = (
    # camera
    "orbit", "push_in_cam", "pull_back_cam", "low_angle",
    "high_crane_cam", "close_quarter_cam", "wide_establish_cam",
    "viewpoint_switch", "capture_passes", "height_rising",
    "height_falling",
    # preset names the AI naturally uses as technique ids
    "orbit_left", "orbit_right", "wide_establish",
    "push_in", "pull_back", "high_crane", "low_hero",
    "speed_ramp_fast", "speed_ramp_slow", "beat_pulse",
    "skillshot_emphasis", "zoom_punch", "shake", "bloom",
    "flash_white", "fade_out", "fade_in", "orbit_cam",
    "push_cam", "crane_cam", "close_cam", "wide_cam",
    # transition
    "cross_dissolve", "fade_black", "fade_white", "wipe",
    "slide", "zoom_transition", "glitch_pixelize",
    "circle_open", "blur_transition",
    # speed
    "speed_up", "slow_motion", "hit_stop", "punch_in",
    # color
    "lut_warm", "lut_greencut", "lut_sun", "lut_haze",
    "saturation_boost",
    "contrast_boost", "cinema_bars",
    # effect
    "flash", "chromatic_aberration", "bloom_glow",
    "zoom_punch_fx", "shake_fx", "motion_blur_fx",
    "skill_glow", "beat_pulse_fx",
    # audio
    "sfx_ducking", "fade_in_out", "bgm_balance",
    # fix119 catalog expansion (DeepSeek survey of Premiere/
    # AE/Resolve/FCP/Blender/lolnam/film/MV techniques,
    # executable subset only; ~80-100 ids total)
    "cam_crane_up", "cam_crane_down", "cam_whip_pan",
    "cam_dolly_zoom", "cam_orbit_sweep", "cam_push_quick",
    "fx_chromatic_aberration", "fx_lens_barrel",
    "fx_lens_pincushion", "fx_perspective_tilt",
    "fx_rotate_tilt", "fx_edge_pop", "fx_afterimage",
    "fx_freeze_frame", "fx_color_invert",
    "fx_monochrome_flash", "fx_light_streak",
    "fx_radial_blur", "fx_directional_shake",
    "fx_glow_soft", "fx_vignette", "fx_shadow_lift",
    "fx_directional_blur", "fx_sharpen_crisp",
    "fx_soft_focus",
    "col_teal_orange", "col_bleach_bypass", "col_cool_blue",
    "col_magenta_tint", "col_noir",
    "col_selective_saturation",
    "spd_hit_stop", "spd_ramp_up", "spd_ramp_down",
    "spd_slow_kill",
    "tr_radial", "tr_zoomin", "tr_circleopen",
    "tr_smoothleft", "tr_fadewhite", "tr_dissolve",
    "tr_pixelize", "tr_hblur", "tr_cut",
    "aud_impact_duck", "aud_beat_pulse",
    "aud_fade_out_finale", "aud_crossfade_cut",
    # fix127 (Aimin 2026-12-20: 全部いれよ): character-ROI /
    # skill-emphasis techniques.  Every id below has a real
    # execution path in one_click (both render paths) or, for
    # fx_skill_slow / fx_time_dilation, in the speed-ramp
    # segments applied here; aud_skill_* ride the BGM mix.
    "fx_mosaic_character", "fx_pixel_dissolve",
    "fx_skill_aura", "fx_skill_outline",
    "fx_skill_color_wash", "fx_background_desat",
    "fx_depth_blur", "fx_skill_impact_ring",
    "fx_speed_lines", "fx_chromatic_burst",
    "fx_impact_frame", "fx_skill_slow", "fx_skill_push",
    "fx_pre_skill_darken", "fx_skill_anticipation_zoom",
    "fx_target_lock_reticle", "fx_time_dilation",
    "fx_skill_release", "fx_ground_ripple",
    "aud_skill_duck", "aud_skill_accent",
    # fix130: shake kinds (render executes both paths;
    # shake_intensity weak/medium/strong, default medium)
    # + new fx/col ids (render executes both paths).
    # fx_afterimage already existed above (fix119).
    "shake_translate_x", "shake_translate_y",
    "shake_rotate_snap", "shake_sway", "shake_bass_pulse",
    "fx_rgb_split", "fx_anamorphic_streak", "fx_halation",
    "col_duotone", "col_split_tone", "fx_zoom_blur_center",
    "fx_silhouette_glow", "fx_shockwave", "fx_particle_burst",
    # fix130b (Aimin 2026-12-21): kill-moment camera work is
    # NOT shake-only.  Non-shake camera techniques the AI can
    # choose per scene, incl. an intentional still hold.
    "cam_push_in_fast", "cam_push_in_slow",
    "cam_push_in_after_kill", "cam_orbit_reverse",
    "cam_orbit_accel", "cam_hold_angle", "cam_tilt_up",
    "cam_tilt_down", "cam_pull_back_fast",
    "cam_pull_back_slow", "cam_hold_still", "cam_fov_narrow",
    "cam_fov_wide", "cam_follow_lead", "cam_follow_lag",
    "cam_subject_size",
    # fix131 (janetto technique book): decisive-frame hold
    # and low-saturation aftermath; the only genuinely new
    # ids -- white-sky is a composition guideline, VFX-only
    # is neg_no_extra_fx, peripheral blur is fx_radial_blur /
    # fx_depth_blur with updated numbers.
    "cam_decisive_hold", "col_low_saturation_aftermath",
    # fix218 zoom types (execute via zoom_type envelope)
    "zoom_approach_push", "zoom_snap_cut", "zoom_slow_push",
    "zoom_pull_back_reveal", "zoom_orbit", "zoom_dolly",
    "zoom_static_hold", "zoom_pull_then_push",
)
# fix130 catalog audit removals: ids that still cannot execute
# after director-side field mapping.  keyframe_camera only
# duplicated camera_mode=free (free camera itself stays, via
# that field + camera_keyframes); cam_focus_* need a focus
# plane the replay filming does not have (fx_depth_blur /
# fx_soft_focus cover the executable blur looks).
REMOVED_TECHNIQUES = {
    "keyframe_camera": "camera_mode=free+camera_keyframesの"
                       "重複ラベルで単独実行経路なし",
    "cam_focus_pull": "リプレイ撮影にピント面が無く実行不可"
                      "（fx_depth_blurで代替）",
    "cam_focus_push": "リプレイ撮影にピント面が無く実行不可"
                      "（fx_soft_focusで代替）",
}
SHAKE_TECHNIQUES = (
    "shake_translate_x", "shake_translate_y",
    "shake_rotate_snap", "shake_sway", "shake_bass_pulse",
)
VALID_SHAKE_INTENSITIES = ("weak", "medium", "strong")
FIX130_TECHNIQUES = SHAKE_TECHNIQUES + (
    "fx_rgb_split", "fx_anamorphic_streak", "fx_halation",
    "col_duotone", "col_split_tone", "fx_zoom_blur_center",
    "fx_silhouette_glow", "fx_shockwave", "fx_particle_burst",
    "cam_push_in_fast", "cam_push_in_slow",
    "cam_push_in_after_kill", "cam_orbit_reverse",
    "cam_orbit_accel", "cam_hold_angle", "cam_tilt_up",
    "cam_tilt_down", "cam_pull_back_fast",
    "cam_pull_back_slow", "cam_hold_still", "cam_fov_narrow",
    "cam_fov_wide", "cam_follow_lead", "cam_follow_lag",
    "cam_subject_size",
)
# Kill-moment camera techniques (fix130b): shake kinds AND
# non-shake camera moves AND cam_hold_still are all legitimate
# AI choices; no shake is ever mandatory.  Render contract:
# each id executes in both render paths, strength from
# shake_intensity (weak/medium/strong, default medium).
# DeepSeek fix130 confirmed spec: 18 kill-moment camera
# techniques + 5 shake kinds.  cam_tilt_down is the added
# 18th id (17 listed + tilt pair completion).
KILL_CAMERA_TECHNIQUES_18 = (
    "cam_push_in_fast", "cam_push_in_slow",
    "cam_push_in_after_kill", "cam_orbit_reverse",
    "cam_orbit_accel", "cam_hold_angle", "cam_crane_up",
    "cam_crane_down", "cam_tilt_up", "cam_tilt_down",
    "cam_pull_back_fast", "cam_pull_back_slow",
    "cam_hold_still", "cam_fov_narrow", "cam_fov_wide",
    "cam_follow_lead", "cam_follow_lag", "cam_subject_size",
)
KILL_CAMERA_TECHNIQUES = KILL_CAMERA_TECHNIQUES_18 + \
    SHAKE_TECHNIQUES
KILL_CAMERA_HOLD_TECHNIQUES = (
    "cam_hold_still", "cam_hold_angle")
VALID_KILL_CAMERA_TIMINGS = ("before", "at", "after")
KILL_CAMERA_FAMILIES = {
    **{t: "shake" for t in SHAKE_TECHNIQUES},
    "cam_push_in_fast": "push", "cam_push_in_slow": "push",
    "cam_push_in_after_kill": "push",
    "cam_orbit_reverse": "orbit",
    "cam_orbit_accel": "orbit",
    "cam_hold_angle": "hold", "cam_hold_still": "hold",
    "cam_crane_up": "crane", "cam_crane_down": "crane",
    "cam_tilt_up": "tilt", "cam_tilt_down": "tilt",
    "cam_pull_back_fast": "pull",
    "cam_pull_back_slow": "pull",
    "cam_fov_narrow": "fov", "cam_fov_wide": "fov",
    "cam_follow_lead": "follow", "cam_follow_lag": "follow",
    "cam_subject_size": "subject_size",
}
# fix127 ids, for metrics / tests / catalog completeness.
FIX127_TECHNIQUES = (
    "fx_mosaic_character", "fx_pixel_dissolve",
    "fx_skill_aura", "fx_skill_outline",
    "fx_skill_color_wash", "fx_background_desat",
    "fx_depth_blur", "fx_skill_impact_ring",
    "fx_speed_lines", "fx_chromatic_burst",
    "fx_impact_frame", "fx_skill_slow", "fx_skill_push",
    "fx_pre_skill_darken", "fx_skill_anticipation_zoom",
    "fx_target_lock_reticle", "fx_time_dilation",
    "fx_skill_release", "fx_ground_ripple",
    "aud_skill_duck", "aud_skill_accent",
)
# fix119 technique system tags for diversity gates.
# fix140 (Aimin montage_29 24s: mosaic unnecessary):
# fx_mosaic_character is never presented as selectable
# (shot catalog / featured / critic reselect).  The id
# stays valid for old direction.json playback.
PRESENTATION_EXCLUDED_TECHNIQUES = frozenset({
    # fix210 (Aimin): no ducking, no audio fades, ever.  The ids
    # stay valid for old direction.json playback but are never
    # presented as selectable and are named corrections if the
    # AI recalls them from training.
    "sfx_ducking", "fade_in_out", "aud_impact_duck",
    "aud_skill_duck", "aud_fade_out_finale",
    "fx_mosaic_character",
    # fix146: fx_skill_impact_ring renders as a drawbox
    # rectangle (montage_32 cyan square frame, Aimin), not a
    # ring.  Excluded from every catalog presentation until
    # fix147 implements a true circular ring and it is
    # visually verified; execution code path stays for old
    # direction.json playback.
    "fx_skill_impact_ring"})
TECHNIQUE_SYSTEMS = {}
for _sys, _ids in {
    "camera": ("orbit", "push_in_cam", "pull_back_cam",
               "low_angle", "high_crane_cam",
               "close_quarter_cam", "wide_establish_cam",
               "viewpoint_switch", "capture_passes",
               "height_rising", "height_falling",
               "orbit_left",
               "orbit_right", "wide_establish", "push_in",
               "pull_back", "high_crane", "low_hero",
               "orbit_cam", "push_cam", "crane_cam",
               "close_cam", "wide_cam", "cam_crane_up",
               "cam_crane_down", "cam_whip_pan",
               "cam_dolly_zoom", "cam_orbit_sweep",
               "cam_push_quick", "cam_push_in_fast",
               "cam_push_in_slow", "cam_push_in_after_kill",
               "cam_orbit_reverse", "cam_orbit_accel",
               "cam_hold_angle", "cam_tilt_up",
               "cam_tilt_down", "cam_pull_back_fast",
               "cam_pull_back_slow", "cam_hold_still",
               "cam_fov_narrow", "cam_fov_wide",
               "cam_follow_lead", "cam_follow_lag",
               "cam_subject_size", "cam_decisive_hold",
               "fx_skill_push",
               "fx_skill_anticipation_zoom",
               "zoom_approach_push", "zoom_snap_cut",
               "zoom_slow_push", "zoom_pull_back_reveal",
               "zoom_orbit", "zoom_dolly",
               "zoom_static_hold", "zoom_pull_then_push"),
    "lens": ("fx_chromatic_aberration", "fx_lens_barrel",
             "fx_lens_pincushion", "fx_perspective_tilt",
             "fx_rotate_tilt", "chromatic_aberration",
             "fx_rgb_split"),
    "temporal": ("fx_afterimage", "fx_freeze_frame",
                 "spd_hit_stop", "spd_ramp_up",
                 "spd_ramp_down", "spd_slow_kill",
                 "speed_up", "slow_motion", "hit_stop",
                 "speed_ramp_fast", "speed_ramp_slow",
                 "motion_blur_fx", "fx_skill_slow",
                 "fx_time_dilation"),
    "color": ("lut_warm", "lut_greencut", "lut_sun",
              "lut_haze",
              "saturation_boost", "contrast_boost",
              "cinema_bars", "col_teal_orange",
              "col_bleach_bypass", "col_cool_blue",
              "col_magenta_tint", "col_noir",
              "col_selective_saturation",
              "col_low_saturation_aftermath",
              "fx_color_invert", "fx_monochrome_flash",
              "skillshot_emphasis", "skill_glow",
              "col_duotone", "col_split_tone"),
    "light": ("bloom", "flash", "flash_white",
              "bloom_glow", "fx_light_streak",
              "fx_glow_soft", "fx_vignette",
              "fx_shadow_lift", "beat_pulse",
              "beat_pulse_fx", "fx_anamorphic_streak",
              "fx_halation"),
    "spatial": ("fx_edge_pop", "fx_radial_blur",
                "fx_directional_shake",
                "fx_directional_blur", "fx_sharpen_crisp",
                "fx_soft_focus", "shake", "shake_fx",
                "zoom_punch", "zoom_punch_fx", "punch_in",
                "shake_translate_x", "shake_translate_y",
                "shake_rotate_snap", "shake_sway",
                "shake_bass_pulse", "fx_zoom_blur_center"),
    "transition": ("cross_dissolve", "fade_black",
                   "fade_white", "wipe", "slide",
                   "zoom_transition", "glitch_pixelize",
                   "circle_open", "blur_transition",
                   "fade_out", "fade_in", "tr_radial",
                   "tr_zoomin", "tr_circleopen",
                   "tr_smoothleft", "tr_fadewhite",
                   "tr_dissolve", "tr_pixelize", "tr_hblur",
                   "tr_cut"),
    "audio": ("sfx_ducking", "fade_in_out", "bgm_balance",
              "aud_impact_duck", "aud_beat_pulse",
              "aud_fade_out_finale", "aud_crossfade_cut",
              "aud_skill_duck", "aud_skill_accent"),
    # fix127 systems: character-ROI follow, masking and
    # skill emphasis are their own diversity axes, so picking
    # e.g. aura+mosaic+speed_lines counts as 3 systems, not 1.
    "masking": ("fx_mosaic_character", "fx_pixel_dissolve"),
    "character_follow": ("fx_skill_aura", "fx_skill_outline",
                         "fx_skill_color_wash",
                         "fx_background_desat",
                         "fx_depth_blur",
                         "fx_target_lock_reticle",
                         "fx_silhouette_glow"),
    "skill_emphasis": ("fx_skill_impact_ring",
                       "fx_speed_lines",
                       "fx_chromatic_burst",
                       "fx_impact_frame",
                       "fx_pre_skill_darken",
                       "fx_skill_release",
                       "fx_ground_ripple", "fx_shockwave",
                       "fx_particle_burst"),
}.items():
    for _tid in _ids:
        TECHNIQUE_SYSTEMS[_tid] = _sys
# fix128 metric split: camera/colour are the foundation every
# shot stands on (a camera system repeating is not by itself
# monotony and must never force dropping camera work); the
# appearance systems are what the eye reads as "the same trick
# again", so only their 3-in-a-row runs are scored.  Every
# TECHNIQUE_SYSTEMS value is classified explicitly below.
FOUNDATION_SYSTEMS = ("camera", "color")
APPEARANCE_SYSTEMS = ("light", "temporal", "spatial", "lens",
                      "transition", "masking",
                      "character_follow", "skill_emphasis",
                      "audio")
SYSTEM_CLASSIFICATION = {
    **{s: "foundation" for s in FOUNDATION_SYSTEMS},
    **{s: "appearance" for s in APPEARANCE_SYSTEMS},
}
HIGH_RISK_TECHNIQUES = ("fx_color_invert",
                        "fx_monochrome_flash",
                        # fix127: near-single-frame impact;
                        # consecutive use reads as flicker.
                        "fx_impact_frame")
# fix127: pairs that cancel each other out on one shot.
# Naming both is a named retry target, never a program
# rewrite.  fx_mosaic_character has NO count cap: how often
# it appears is the AI's call (Aimin 2026-12-20).
TECHNIQUE_CONFLICTS = (
    ("aud_skill_duck", "aud_skill_accent"),
    ("fx_mosaic_character", "fx_pixel_dissolve"),
    ("fx_background_desat", "fx_skill_color_wash"),
    # fix130: verified-id cancelling pairs (named violation,
    # AI drops one; program never merges/clamps them away)
    ("fx_monochrome_flash", "fx_skill_color_wash"),
    ("fx_color_invert", "flash"),
    ("fx_color_invert", "fx_monochrome_flash"),
    ("fx_soft_focus", "fx_sharpen_crisp"),
    ("fx_background_desat", "col_selective_saturation"),
    ("spd_slow_kill", "speed_up"),
    ("col_noir", "col_teal_orange"),
    ("fx_mosaic_character", "fx_skill_outline"),
)
def _technique_conflicts(techniques):
    """fix130: cancelling pairs present in one shot, incl.
    cam_hold_still vs any shake/punch id (still means still)."""
    tech = set(techniques or [])
    pairs = [(a, b) for a, b in TECHNIQUE_CONFLICTS
             if a in tech and b in tech]
    if "cam_hold_still" in tech:
        for t in sorted(tech & (set(SHAKE_TECHNIQUES)
                                | {"shake", "shake_fx",
                                   "punch_in",
                                   "cam_push_in_fast",
                                   "fx_directional_shake"})):
            pairs.append(("cam_hold_still", t))
    return pairs


# --- fix131 negative techniques (janetto technique book,
# DeepSeek design 2026-12-21, Aimin: follow it).  "Not doing"
# is an explicit AI choice, declared OUTSIDE the techniques
# cap of 6: global neg_profile (required declaration, empty
# list = impact type, max 8) + per-shot neg (optional, max
# 4); effective = union.  A declared neg that contradicts
# the same shot's techniques/fields is a named correction
# problem (retry, then AI-failure stop); the program never
# drops either side itself.  No forced either/or: declaring
# nothing is valid, it just means no restraint was chosen.
NEG_TECHNIQUES = (
    "neg_no_shake", "neg_no_flash", "neg_no_extra_fx",
    "neg_no_kill_text", "neg_no_fullscreen_blur",
    "neg_no_xfade", "neg_no_repush", "neg_no_rapid_cut",
)
NEG_DESCRIPTIONS = {
    "neg_no_shake": "キル瞬間にシェイクを使わない",
    "neg_no_flash": "フラッシュ/発光バーストを使わない",
    "neg_no_extra_fx": "エフェクトを重ねすぎない（fx_*は最大1個。個別の抑制は他のneg_*で）",
    "neg_no_kill_text": "キル文字を出さない",
    "neg_no_fullscreen_blur": "全面ブラーを使わない（周辺のみ可）",
    "neg_no_xfade": "xfadeを使わずハードカット",
    "neg_no_repush": "キル後に寄り直さない",
    "neg_no_rapid_cut": "細かく切らない（カット間隔8秒以上）",
}
NEG_PROFILE_MAX = 4  # fix139: 8/8 declaration killed all fx (montage_28)
NEG_SHOT_MAX = 4
# Real-catalog mapping (audit fix131; DeepSeek ids were
# assumed: fx_flash->flash/flash_white, fx_bloom_burst->
# bloom/bloom_glow, tr_hard_cut->tr_cut).
_NEG_BLOCKED_TECHNIQUES = {
    "neg_no_shake": frozenset(SHAKE_TECHNIQUES) | {
        "shake", "shake_fx", "fx_directional_shake"},
    # fix221: fx_glow_soft converts to kill_effect
    # bloom_burst, so offering it under neg_no_flash made
    # the AI pick a guaranteed neg_conflict (review A-2).
    "neg_no_flash": frozenset({
        "flash", "flash_white", "bloom", "bloom_glow",
        "fx_impact_frame", "fx_monochrome_flash",
        "fx_glow_soft"}),
    # fx_radial_blur (centre-protected, periphery only) and
    # fx_depth_blur (background ROI) stay allowed.
    "neg_no_fullscreen_blur": frozenset({
        "blur_transition", "tr_hblur", "fx_soft_focus"}),
    "neg_no_xfade": frozenset({
        t for t in VALID_TECHNIQUES
        if (t.startswith("tr_") and t != "tr_cut")} | {
        "cross_dissolve", "fade_black", "fade_white", "wipe",
        "slide", "zoom_transition", "glitch_pixelize",
        "circle_open", "blur_transition", "fade_in",
        "fade_out"}),
    "neg_no_repush": frozenset({"cam_push_in_after_kill"}),
}
_NEG_FLASH_KILL_EFFECTS = frozenset({
    "flash", "bloom_burst", "monochrome_flash"})
_NEG_PUSH_TECHNIQUES = frozenset({
    "cam_push_in_fast", "cam_push_in_slow",
    "cam_push_in_after_kill"})


def normalize_neg_list(value, max_items, field):
    """Validate one neg declaration.  Returns (ids, problems).
    Absent -> ([], []) only when field allows absence; the
    caller decides requiredness (global profile required,
    per-shot optional).  Unknown/over-cap = named problems,
    never silent truncation."""
    if value is None:
        return [], []
    if isinstance(value, str):
        value = [t.strip() for t in value.replace(
            ";", ",").split(",") if t.strip()]
    if not isinstance(value, list):
        return [], [f"{field}:not_list"]
    ids, problems = [], []
    for t in value:
        if t not in NEG_TECHNIQUES:
            problems.append(f"{field}_unknown:{t}")
        elif t not in ids:
            ids.append(t)
    if len(ids) > max_items:
        problems.append(
            f"{field}_too_many:{len(ids)}>{max_items}")
    return ids, problems


def effective_neg(row, neg_profile=None):
    """Union of the global profile and the shot's own neg."""
    out = []
    for src in (neg_profile,
                (row or {}).get("neg")
                if isinstance(row, dict) else None):
        ids, _p = normalize_neg_list(src, 99, "neg")
        for t in ids:
            if t not in out:
                out.append(t)
    return out


def neg_conflicts(row, neg_profile=None):
    """Declared neg vs the shot's own choices, by name.

    Returns ["neg_conflict:<neg>+<offender>", ...].  Only
    contradictions with the AI's OWN declaration are named;
    undeclared restraint is never enforced."""
    row = row if isinstance(row, dict) else {}
    neg = effective_neg(row, neg_profile)
    if not neg:
        return []
    tech = set(_row_techniques(row))
    problems = []
    ckm = _row_camera_kill_moment(row) or {}
    ckm_ids = {ckm.get("primary_technique"),
               ckm.get("secondary_technique")} - {None}
    for n in neg:
        blocked = _NEG_BLOCKED_TECHNIQUES.get(n, frozenset())
        for t in sorted(tech & blocked):
            problems.append(f"neg_conflict:{n}+{t}")
        if n == "neg_no_shake":
            for t in sorted(ckm_ids & set(SHAKE_TECHNIQUES)):
                problems.append(f"neg_conflict:{n}+{t}")
            if _is_number(row.get("shake")) \
                    and float(row["shake"]) > 0:
                problems.append(f"neg_conflict:{n}+shake")
        elif n == "neg_no_flash":
            # fix138: numeric flash/bloom fields are flash
            # execution too (montage_27 residual 0.05-0.15
            # under neg_no_flash+neg_no_extra_fx).
            for f in ("flash_brightness", "bloom_opacity"):
                if _is_number(row.get(f)) \
                        and float(row[f]) > 0:
                    problems.append(f"neg_conflict:{n}+{f}")
            eff = set(_row_effective_kill_effects(row))
            dec = _row_declared_kill_effect(row)
            for e in sorted((eff | ({dec} if dec else set()))
                            & _NEG_FLASH_KILL_EFFECTS):
                problems.append(
                    f"neg_conflict:{n}+kill_effect:{e}")
        elif n == "neg_no_extra_fx":
            # fix139: montage_28 declared all 8 negs and
            # neg_no_extra_fx banned every fx_* + kill_effect,
            # so the kill moment had no effect at all (Aimin:
            # effects sparse).  It now only caps stacking:
            # at most ONE fx_* technique.  Individual
            # restraints (shake/flash/text/blur) are the other
            # neg_* ids; flash/bloom numerics belong to
            # neg_no_flash only.
            fx = sorted(t for t in tech if t.startswith("fx_"))
            for t in fx[1:]:
                problems.append(f"neg_conflict:{n}+{t}")
        elif n == "neg_no_kill_text":
            text = row.get("ai_text")
            if isinstance(text, str) and text.strip():
                problems.append(f"neg_conflict:{n}+ai_text")
        elif n == "neg_no_repush":
            if ckm.get("timing") == "after":
                for t in sorted(ckm_ids & _NEG_PUSH_TECHNIQUES):
                    if f"neg_conflict:{n}+{t}" not in problems:
                        problems.append(
                            f"neg_conflict:{n}+{t}")
    return problems



def neg_banned_techniques(neg_ids):
    """Technique ids the AI's own neg declaration forbids.

    fix135: montage_27 run 3 global passed attempt 0, then
    shot-001 failed all 3 attempts on neg conflicts: the
    shot prompt still listed every fx_*/shake id in the
    catalog, the output template showed shake=0.8, and the
    generic correction suggested kill_effect=bloom_burst --
    the prompt itself contradicted the declared profile.
    Filtering the catalog/template by the declaration is
    execution of the AI's decision, not a new decision."""
    banned = set()
    for n in neg_ids or []:
        banned |= set(_NEG_BLOCKED_TECHNIQUES.get(n, ()))
        # fix139: neg_no_extra_fx caps fx stacking at 1;
        # it bans no id from the catalog.
        if n == "neg_no_shake":
            banned |= set(SHAKE_TECHNIQUES)
    return banned


def neg_exclusion_text(neg_profile=None, problems=None):
    """fix220: explicit neg exclusions for prompt/correction.

    montage_56: the AI kept declaring neg_no_flash /
    neg_no_extra_fx while also picking bloom/fx ids, burning
    35-58s per re-question.  Name each declared neg with the
    exact ids/fields it excludes and, on correction, the
    concrete conflict pairs: drop ONE side (the neg or the
    offender) -- the AI chooses which; the program never
    rewrites either side into a finished plan."""
    neg = [n for n in (neg_profile or [])
           if n in NEG_TECHNIQUES]
    pairs = []
    for prob in problems or []:
        m = re.search(r"neg_conflict:([^\s,\]]+)", str(prob))
        if m and m.group(1) not in pairs:
            pairs.append(m.group(1))
    if not neg and not pairs:
        return ""
    parts = []
    if pairs:
        parts.append(
            "neg矛盾の訂正必須: " + ", ".join(pairs)
            + " は同時選択禁止。どちらか一方を外すこと"
            "（neg宣言を外すか、矛盾するtechnique/数値を"
            "外すかはあなたの判断。両方残す回答は無効）")
    for n in neg:
        banned = sorted(neg_banned_techniques([n]))
        extra = ""
        if n == "neg_no_shake":
            extra = "、shake=0"
        elif n == "neg_no_flash":
            extra = ("、flash/bloom数値=0・kill_effect="
                     "flash/bloom_burst/monochrome_flash禁止")
        elif n == "neg_no_extra_fx":
            extra = "、fx_*最大1個"
        elif n == "neg_no_kill_text":
            extra = "、ai_textは空"
        parts.append(f"{n}宣言中{extra}")
    return "。".join(parts) + "。"


def reconcile_neg_conflicts(row, neg_profile=None):
    """Enforce the AI's own neg declaration on its shot row.

    fix135 completion-first (same principle as fix134
    neg_no_xfade): after correction retries, if the ONLY
    problems are neg conflicts, the declaration wins over
    the contradictory subordinate picks -- banned technique
    ids are dropped, shake=0, kill_effect=none, ai_text
    cleared, a banned kill-moment primary becomes
    cam_hold_still (doing nothing).  Returns (row, actions);
    the caller re-validates and only accepts a clean row.
    Presentation stays AI-decided: restraint was declared
    by the AI in the global plan / shot neg."""
    import copy as _copy
    row = _copy.deepcopy(row) if isinstance(row, dict) else {}
    neg = effective_neg(row, neg_profile)
    banned = neg_banned_techniques(neg)
    actions = []
    tech = _row_techniques(row)
    kept = [t for t in tech if t not in banned]
    if kept != tech:
        actions.append(
            "drop_techniques:" + ",".join(
                t for t in tech if t in banned))
        row["techniques"] = kept
    if "neg_no_shake" in neg and _is_number(row.get("shake")) \
            and float(row["shake"]) > 0:
        row["shake"] = 0
        actions.append("shake=0")
    if "neg_no_flash" in neg \
            and _row_declared_kill_effect(row) in \
            _NEG_FLASH_KILL_EFFECTS:
        row["kill_effect"] = "none"
        actions.append("kill_effect=none")
    if "neg_no_extra_fx" in neg:
        _fx = [t for t in _row_techniques(row)
               if t.startswith("fx_")]
        if len(_fx) > 1:
            row["techniques"] = [
                t for t in _row_techniques(row)
                if not t.startswith("fx_") or t == _fx[0]]
            actions.append(
                "fx_cap1:drop " + ",".join(_fx[1:]))
    if "neg_no_flash" in neg:
        # fix138: declaration wins over numeric flash/bloom.
        for f in ("flash_brightness", "bloom_opacity"):
            if _is_number(row.get(f)) and float(row[f]) > 0:
                row[f] = 0
                actions.append(f"{f}=0")
    if "neg_no_kill_text" in neg and isinstance(
            row.get("ai_text"), str) and row["ai_text"].strip():
        row["ai_text"] = ""
        actions.append("ai_text=''")
    ckm = row.get("camera_kill_moment")
    if isinstance(ckm, dict):
        for key in ("primary_technique", "secondary_technique"):
            v = ckm.get(key)
            bad = v in banned or (
                "neg_no_repush" in neg
                and ckm.get("timing") == "after"
                and v in _NEG_PUSH_TECHNIQUES)
            if bad:
                ckm[key] = ("cam_hold_still"
                            if key == "primary_technique"
                            else None)
                actions.append(f"{key}={ckm[key]}")
    return row, actions



# fix136: systemic completion-first shot reconcile.
# montage_27 failed four times in a row, each time on a
# different structural/contradiction gate (neg_profile
# template, shot_groups notation, neg conflicts in
# shot-001, then neg+kill_effect/secondary in shot-005)
# while the AI's presentation itself was present and
# usable.  Whack-a-mole per gate does not converge for a
# 4B: every attempt trades one named problem for another.
# After the correction retries, the least-problem AI
# candidate is reconciled: equivalent forms translated,
# the AI's own declarations enforced, subordinate fields
# derived/clamped from the AI's other choices.  Hard stop
# remains only when there is no usable AI presentation at
# all (missing/unparseable, or core camera+effect+colour
# choices absent).  No declaration is fabricated and no
# presentation is invented: every repair either executes
# a choice the AI already made or removes a subordinate
# pick that contradicts it.
_SHOT_ENUM_SYNONYMS = {
    "tier": {"low": "quiet", "mid": "medium",
             "middle": "medium", "high": "hot"},
    "lut": {"warm_red": "warm", "red": "warm",
            "orange": "warm", "green": "greencut",
            "teal": "greencut", "cyan": "greencut",
            "blue": "sun", "yellow": "sun",
            "gold": "sun"},
    "camera_track_target": {"hero": "protagonist",
                            "self": "protagonist",
                            "enemy": "victim",
                            "center": "midpoint",
                            "centre": "midpoint"},
    "transition_in": {"hard_cut": "cut", "none": "cut",
                      "crossfade": "fade",
                      "cross_dissolve": "dissolve",
                      "fade_black": "fadeblack",
                      "fade_white": "fadewhite"},
    "skillshot_timing": {"before": "pre_kill",
                         "pre": "pre_kill",
                         "at": "kill", "after": "post_kill",
                         "post": "post_kill"},
    "kill_effect": {"bloom": "bloom_burst",
                    "glow": "bloom_burst",
                    "zoom": "zoom_punch",
                    "punch": "zoom_punch",
                    "mono_flash": "monochrome_flash",
                    "invert": "color_invert",
                    "blur": "radial_blur",
                    "no_effect": "none", "": "none"},
    "beat_effect": {"pulse": "both",
                    "camera": "camera_pulse",
                    "effect": "effect_pulse"},
    "camera_mode": {"sequence": "preset_sequence",
                    "keyframes": "free",
                    "keyframe": "free"},
    "motion_blur": {"off": "none", "weak": "low",
                    "medium": "medium", "high": "strong"},
    "distance_band": {"near": "close", "middle": "mid",
                      "medium": "mid", "wide": "far"},
    "pitch_band": {"middle": "mid", "medium": "mid"},
    "height_transition": {"up": "rising", "down": "falling",
                          "flat": "none", "": "none"},
}
_SHOT_ENUM_VALID = {
    "tier": VALID_TIERS, "lut": VALID_LUTS,
    "camera_track_target": VALID_TRACK_TARGETS,
    "transition_in": VALID_TRANSITIONS,
    "skillshot_color": VALID_SS_COLORS,
    "skillshot_timing": VALID_SS_TIMINGS,
    "kill_effect": VALID_KILL_EFFECTS,
    "beat_effect": VALID_BEAT_EFFECTS,
    "camera_mode": VALID_CAMERA_MODES,
    "motion_blur": VALID_MOTION_BLUR,
    "distance_band": VALID_DISTANCE_BANDS,
    "pitch_band": VALID_PITCH_BANDS,
    "height_transition": VALID_HEIGHT_TRANSITIONS,
}
# fix210: numeric presentation fields list ONLY (for
# numeric-string repair).  The values are NOT defaults any
# more: a missing number is a named correction, never filled.
_SHOT_NUM_NEUTRAL = {
    "camera_distance_mult": 1.15, "camera_yaw_offset_deg": 0.0,
    "camera_base_yaw_deg": 0.0,
    "camera_pitch_deg": 42.0, "punch_strength": 0.5,
    "speed_ramp_slow": 0.85, "speed_ramp_fast": 1.05,
    "skillshot_emphasis": 0.5, "saturation": 1.0,
    "contrast": 1.0, "bloom_opacity": 0.0, "shake": 0.0,
    "flash_brightness": 0.0, "cinema_bar_fraction": 0.0,
}


def _shot_has_presentation(row):
    """Core AI presentation present?  Camera choice plus at
    least one of effect/colour/techniques.  Without this
    there is nothing to reconcile and the AI-required stop
    stands."""
    if not isinstance(row, dict):
        return False
    camera = (row.get("camera_preset")
              or row.get("camera_style")
              or row.get("viewpoint_sequence")
              or row.get("camera_kill_moment"))
    creative = (row.get("kill_effect")
                or row.get("skillshot_color")
                or row.get("techniques")
                or row.get("lut"))
    return bool(camera and creative)


def reconcile_shot_candidate(row, neg_profile=None):
    """fix210: format repair ONLY.  Numeric strings, enum
    synonyms/case, and same-meaning restatements of the AI's
    own explicit fields (kill_effect named in techniques,
    camera_preset named in viewpoint/segments/passes,
    viewpoint=[preset], one capture pass = preset+bands the
    AI stated, target_focus from an explicit protagonist/
    victim track target).  Missing/invalid presentation
    values are NEVER filled with program defaults (no pitch42,
    no technique refill, no killer_only, no neutral enums):
    they stay missing so missing_required_ai_fields names
    them for corrective re-question, then AI-required stop.
    The AI's own neg declaration still wins over subordinate
    picks (reconcile_neg_conflicts, fix135)."""
    import copy as _copy
    row = _copy.deepcopy(row) if isinstance(row, dict) else {}
    actions = []

    def _set(field, value, why):
        if row.get(field) != value:
            row[field] = value
            actions.append(f"{field}={value!r}({why})")

    # numeric strings -> numbers (equivalent form)
    for f in list(_SHOT_NUM_NEUTRAL) + [
            "subject_occupancy_target_pct",
            "push_in_rate_pct_per_s", "push_in_duration_s"]:
        v = row.get(f)
        if isinstance(v, str):
            try:
                row[f] = float(v.strip().rstrip("%"))
                actions.append(f"{f}:str->num")
            except ValueError:
                pass
    # enum synonyms / case / whitespace (same meaning)
    for f, valid in _SHOT_ENUM_VALID.items():
        v = row.get(f)
        if isinstance(v, str) and v not in valid:
            key = v.strip().lower().replace("-", "_") \
                .replace(" ", "_")
            syn = _SHOT_ENUM_SYNONYMS.get(f, {}).get(key)
            if syn in valid:
                _set(f, syn, f"synonym:{v}")
            elif key in valid:
                _set(f, key, "case")
    # kill_effect the AI itself named in techniques
    if row.get("kill_effect") not in VALID_KILL_EFFECTS:
        eff = technique_kill_effect(_row_techniques(row))
        if eff:
            _set("kill_effect", eff, "from techniques")
    # camera preset the AI itself named in its own fields
    presets = _valid_preset_names()
    if presets and row.get("camera_preset") not in presets:
        cand = None
        for src in (row.get("viewpoint_sequence") or [],
                    [x.get("preset") for x in
                     (row.get("camera_segments") or [])
                     if isinstance(x, dict)],
                    [x.get("preset") for x in
                     (row.get("capture_passes") or [])
                     if isinstance(x, dict)]):
            cand = next((x for x in src if x in presets),
                        None)
            if cand:
                break
        style_map = {"orbit": "orbit_right",
                     "push_in": "push_in",
                     "pull_out": "pull_back",
                     "crane": "high_crane"}
        cand = cand or style_map.get(row.get("camera_style"))
        if cand in presets:
            _set("camera_preset", cand, "from own fields")
    # viewpoint_sequence absent -> [AI's preset] (same choice);
    # a present-but-invalid list stays for the gate to name.
    if row.get("viewpoint_sequence") is None and \
            row.get("camera_preset") in presets:
        _set("viewpoint_sequence", [row["camera_preset"]],
             "from camera_preset")
    # capture_passes absent -> one pass from preset+bands the
    # AI stated; missing bands stay missing (no "mid" fill).
    if row.get("capture_passes") is None and \
            row.get("camera_preset") in presets and \
            row.get("distance_band") in VALID_DISTANCE_BANDS and \
            row.get("pitch_band") in VALID_PITCH_BANDS:
        _set("capture_passes", [{
            "preset": row["camera_preset"],
            "distance_band": row["distance_band"],
            "pitch_band": row["pitch_band"]}],
            "from camera_preset+bands")
    # target_focus from explicit protagonist/victim target
    # only; midpoint/absent stays missing for re-question.
    tf = row.get("target_focus")
    if not (isinstance(tf, dict)
            and _is_number(tf.get("killer"))
            and _is_number(tf.get("victim"))):
        tgt = row.get("camera_track_target")
        if tgt == "protagonist":
            _set("target_focus", {"killer": 1.0, "victim": 0.0},
                 "from camera_track_target")
        elif tgt == "victim":
            _set("target_focus", {"killer": 0.0, "victim": 1.0},
                 "from camera_track_target")
    # fallback list dedupe (format only; invalid stays named)
    fb = row.get("target_focus_fallback")
    if isinstance(fb, list):
        keep = list(dict.fromkeys(fb))
        if keep != fb:
            _set("target_focus_fallback", keep, "dedupe")
    # techniques: string split + dedupe only.  Unknown ids,
    # conflicts, over-cap and <2 stay for the gate to name;
    # no refill from camera/colour (fix210).
    tech = _row_techniques(row)
    if isinstance(tech, str):
        tech = [t.strip() for t in tech.replace(
            ";", ",").split(",") if t.strip()]
    if isinstance(tech, list):
        deduped = list(dict.fromkeys(
            t for t in tech if isinstance(t, str)))
        if deduped != tech:
            actions.append("techniques:dedupe")
        row["techniques"] = deduped
    # AI's own neg declaration wins (fix135)
    row, neg_actions = reconcile_neg_conflicts(
        row, neg_profile)
    actions += neg_actions
    return row, actions


def neg_global_problems(result, n_shots=None):
    """Global neg gates: profile declaration itself plus the
    two plan-level restraints (xfade seconds, cut cadence)."""
    result = result if isinstance(result, dict) else {}
    problems = []
    if "neg_profile" not in result:
        # Required declaration; [] is a valid impact-type
        # choice, absence is not (old cached plans re-ask).
        problems.append("neg_profile")
        return problems
    profile, probs = normalize_neg_list(
        result.get("neg_profile"), NEG_PROFILE_MAX,
        "neg_profile")
    problems += probs
    edit = [e for e in (result.get("edit_plan") or [])
            if isinstance(e, dict)]
    # fix134: neg_no_xfade + transition_seconds>0.05 is NOT
    # a rejection.  montage_27 run 2 (5/5) and the fix134
    # probe showed the 4B declares neg_no_xfade (template
    # example) yet writes 0.06-0.14s from the edit_plan
    # example and never zeroes it on correction.  The
    # declaration is the AI's presentation decision;
    # transition_seconds is a subordinate execution
    # parameter, so validate_edit_output_plan executes the
    # declared hard cut (cut/0s).  Wanting xfade stays
    # available by dropping neg_no_xfade from the profile.
    if "neg_no_rapid_cut" in profile and edit:
        n = len(edit)
        groups, gprob, _gd = normalize_shot_groups(
            result.get("shot_groups"), n,
            kill_order=result.get("kill_order"))
        if not gprob:
            durs = [_finite(e.get("shot_duration_seconds"),
                            0.0) for e in edit]
            for gi, g in enumerate(groups):
                total = sum(durs[p] for p in
                            g["kill_positions"]
                            if p < len(durs))
                if total < 8.0:
                    problems.append(
                        f"neg_conflict:neg_no_rapid_cut+"
                        f"shot_groups[{gi}]:{total:.1f}s<8s")
    return problems


def neg_metrics(result):
    """fix131 verification numbers for logs/direction JSON."""
    result = result if isinstance(result, dict) else {}
    shots = [r for r in (result.get("shots") or [])
             if isinstance(r, dict)]
    profile, _p = normalize_neg_list(
        result.get("neg_profile"), NEG_PROFILE_MAX,
        "neg_profile")
    n = len(shots)
    declared = [effective_neg(r, profile) for r in shots]
    def _rate(pred):
        return (round(sum(1 for r in shots if pred(r)) / n, 3)
                if n else None)
    edit = [e for e in (result.get("edit_plan") or [])
            if isinstance(e, dict)]
    durs = [_finite(e.get("shot_duration_seconds"), 0.0)
            for e in edit]
    groups, _gp, _gd = normalize_shot_groups(
        result.get("shot_groups"), len(edit),
        kill_order=result.get("kill_order"))
    group_durs = [sum(durs[p] for p in g["kill_positions"]
                      if p < len(durs)) for g in groups]
    return {
        "plan_neg_profile_declared": "neg_profile" in result,
        "neg_profile": profile,
        "neg_declaration_rate": (
            round(sum(1 for d in declared if d) / n, 3)
            if n else None),
        "neg_no_shake_rate": (
            round(sum(1 for d in declared
                      if "neg_no_shake" in d) / n, 3)
            if n else None),
        "neg_conflict_count": sum(
            len(neg_conflicts(r, profile)) for r in shots),
        "cut_cadence_avg_s": (
            round(sum(group_durs) / len(group_durs), 2)
            if group_durs else None),
        "cut_cadence_min_s": (
            round(min(group_durs), 2) if group_durs else None),
        "kill_moment_extra_fx_rate": _rate(
            lambda r: any(t.startswith("fx_")
                          for t in _row_techniques(r))),
        "kill_text_present_rate": _rate(
            lambda r: isinstance(r.get("ai_text"), str)
            and bool(r["ai_text"].strip())),
        "fullscreen_blur_rate": _rate(
            lambda r: bool(set(_row_techniques(r))
                           & _NEG_BLOCKED_TECHNIQUES[
                               "neg_no_fullscreen_blur"])),
        "xfade_usage_rate": (
            round(sum(1 for e in edit
                      if _is_number(
                          e.get("transition_seconds"))
                      and float(e["transition_seconds"]) > 0.05)
                  / len(edit), 3) if edit else None),
    }


def neg_usage_text(prev_choices, neg_profile=None):
    """fix139: show how often each neg was already used so
    the AI sees restraint stacking (montage_28: all 8)."""
    counts = {t: 0 for t in NEG_TECHNIQUES}
    # fix221: count each shot's OWN neg only.  Counting the
    # global profile once per prev shot inflated every
    # profile neg by len(prev) (review S-3).
    for c in prev_choices or []:
        own, _p = normalize_neg_list(
            (c or {}).get("neg") if isinstance(c, dict)
            else None, 99, "neg")
        for t in own:
            if t in counts:
                counts[t] += 1
    return ("- neg使用: "
            + " ".join(f"{t[7:]}={counts[t]}"
                       for t in NEG_TECHNIQUES)
            + "（neg_profile最大4個）")


def _prev_choice_row(row):
    """fix221: the ONE prev_choices row shape.

    Review S-3: the two hand-built copies omitted the
    fix218 fields and per-shot neg, so diversity_deadline
    saw unique=1 forever and fired on every late shot
    (montage_56 root cause), and neg_usage counted only
    the global profile.  Both call sites use this builder.
    """
    row = row if isinstance(row, dict) else {}
    keys = (
        "camera_preset", "viewpoint_sequence", "kill_effect",
        "skillshot_color", "skillshot_emphasis", "tier",
        "beat_effect", "camera_distance_mult",
        "speed_ramp_fast", "speed_ramp_slow",
        "distance_band", "pitch_band", "height_transition",
        "techniques", "camera_kill_moment",
        "shake_intensity", "dominant_color",
        "emphasis_primary", "subject_occupancy_target_pct",
        # fix221: fix218 diversity dimensions + own neg
        "transition_mask", "zoom_type",
        "zoom_endpoint_timing", "merihari_profile", "neg",
        "shake", "bloom_opacity", "flash_brightness")
    out = {k: copy.deepcopy(row.get(k)) for k in keys}
    out["viewpoint_sequence_full"] = copy.deepcopy(
        row.get("viewpoint_sequence"))
    return out


def fx_min_problem(row, role=None, is_finale=False):
    """fix139: climax/finale shots need at least one fx_*
    technique (skill_glow alone does not count) or a
    non-none kill_effect.  montage_28 had fx_* 0/9 and
    kill_effect none 9/9; Aimin: effects sparse."""
    if role not in ("climax", "outro") and not is_finale:
        return None
    row = row if isinstance(row, dict) else {}
    tech = _row_techniques(row)
    if any(t.startswith("fx_") for t in tech):
        return None
    if _row_declared_kill_effect(row) not in (None, "none"):
        return None
    if [e for e in _row_effective_kill_effects(row)
            if e and e != "none"]:
        return None
    return "fx_min:climax_finale_needs_fx"


# fix147: why ask_ai_master_plan last returned None, so the
# UI error can name the real cause instead of always blaming
# Ollama (montage_33 attempt: Ollama was up, shot-010 fx_min
# was not satisfied in 3 attempts).
LAST_AI_MASTER_ERROR = ""


def _set_last_ai_master_error(reason):
    global LAST_AI_MASTER_ERROR
    LAST_AI_MASTER_ERROR = str(reason or "")


def fx_min_eligible_ids(neg_profile=None, row=None):
    """fx_* ids the AI may add to satisfy fx_min: catalog fx
    minus presentation-excluded (impact ring / mosaic) minus
    neg-blocked.  Named in the correction re-question so the
    AI is not left guessing which ids count (fix147)."""
    blocked = set(PRESENTATION_EXCLUDED_TECHNIQUES)
    for neg in effective_neg(row or {}, neg_profile):
        blocked |= set(_NEG_BLOCKED_TECHNIQUES.get(
            neg, frozenset()))
    preferred = (
        "fx_background_desat", "fx_skill_color_wash",
        "fx_skill_aura", "fx_skill_outline", "fx_glow_soft",
        "fx_vignette", "fx_edge_pop", "fx_directional_blur",
        "fx_sharpen_crisp", "fx_chromatic_aberration",
        "fx_skill_release", "fx_ground_ripple")
    return [t for t in preferred
            if t in VALID_TECHNIQUES and t not in blocked]


# fix131 Tier1 principles (janetto technique book): shown at
# the head of every director prompt; Tier2 filters candidates
# by section; the full catalog stays available below.
JANETTO_TIER1 = """\
# janetto型モンタージュの原則（目標動画の技術書）
1. 1戦闘ワンカット。ショット尺は実行可能範囲でAIが決める: 単独shot_duration_seconds 3.2-7.5秒、グループ各件のみ最大15秒（合計はキル間隔+2.8秒以上）。9-13キルなら束ね方もAI判断
2. カメラはワイド追走（占有5-12%）が基本。寄りは山場だけ
3. 山場: 寄り（+20-35%/s、1-2.5s）＋俯角低下（56→20°）＋空が映る構図なら白い空＋スキルVFX発光
4. シェイク/文字/全面ブラー/白フラッシュ無し（neg_*明示）。VFX発光・寄り・色・chromatic fxは使う。山場/フィナーレはfx_*最低1個
5. 色は全体で1つのベースを維持し差し色は山場だけ（土台は自由、実測 赤44/青33/緑22%は参考。teal/cyan固定にせず転ばさない）
6. フィナーレは余韻型。寄り直さず低彩度で終わる
7. 「何もしない」も正当な選択（neg_*とcam_hold_still）
8. キルはショットの約75%位置（前:後=3:1）。リードインを長く、余韻は短く
9. 構成比の目安 opening18/normal30/skillshot30/finale22%（学習フレーム抽出比のソフト目安。強制ではない）"""

# fix133 unit-shot statistics (1,706 unit shots measured
# 2026-12-21: janetto 606 / lolnam 1,064 / shorts 36).
# Plan-layer techniques: guidance + soft scoring + metrics
# only.  These are NOT techniques-field ids and never
# hard-stop generation; completion-first keeps the
# least-violating AI plan (same rule as diversity).
# Category ratios are training-frame sampling ratios, so
# they are soft guidance, not ground truth.  Peak position
# assumes the emphasis (else last) kill of a group is the
# shot peak.
PLAN_TECHNIQUES = {
    "plan_shot_length_target":
        "ショット尺は単独3.2-7.5秒・グループ各件最大15秒の実行範囲でAIが決める",
    "plan_peak_position_75":
        "キルをショットの約75%位置に置く（前:後=3:1）",
    "plan_color_palette_style":
        "赤/暖色主体+青の対比。緑は22-35%以下、teal/cyan固定不適",
    "plan_category_mix":
        "opening18/normal30/skillshot30/finale22%のソフト目安",
    "plan_internal_cut_budget":
        "ショット内カットは原則なし（janetto平均0.15回/shot）",
    "plan_min_shot_seconds":
        "単独3.2秒未満のショットは実行できない",
}
UNIT_SHOT_GUIDANCE = (
    "# plan層技法（単位ショット統計1,706件。ソフト目安で、"
    "外れても停止しない。techniques欄には書かない）\n"
    + "\n".join(f"- {k}: {v}"
                for k, v in PLAN_TECHNIQUES.items())
    + "\njanetto実測尺は長尺参考であり実行指示ではない。実行範囲は単独3.2-7.5秒・グループ各件最大15秒。"
      "lolnam中央値27.2秒、ピーク位置中央値0.75、"
      "支配色janetto赤44/青33/緑22%・lolnam緑59/赤34/青7%。"
      "shot_groups/edit_plan/dominant_color_plan/"
      "kill_order_rolesでこの配分に寄せる判断はあなたがする")

# fix160 (Aimin: proposals 1+3 only, NOT 2; all presentation
# is AI judgment): janetto latest-30 measured material given
# to the AI as reference candidates.  Soft only: no program
# selection, no hard gate, AI may ignore.  Proposal 2
# (length/scene-count distribution) is deliberately absent.
BASE_GRADE_CANDIDATES_TEXT = (
    "- base_grade候補材料（janetto最新30本実測、判断はAI、"
    "無視してよい）: janetto核24本 中央値 彩度0.34/輝度0.41、"
    "montage_37は彩度0.51/輝度0.28で濃く暗い。"
    "明るく淡い土台の具体例: (A) lut=haze + family=white/teal、"
    "通常shot saturation0.95-1.02 contrast0.98-1.04、白霧で"
    "地面を沈めず空/霧を抜く。 (B) lut=sun + family=white/gold、"
    "saturation0.98-1.05、明るい暖色土台。 (C) lut=greencut + "
    "family=teal/white、saturation0.95-1.03、淡い青緑土台。"
    "climaxだけ彩度/色相を跳ねさせると土台との差で山が立つ。"
    "濃い土台が曲/場面に合うならwarm等を自由に選んでよい。"
    # fix168: numeric gap vs the latest measured output, so
    # the AI can judge how far to move (material only; haze
    # or any grade is never forced).
    "数値ギャップ材料: 最新montage_42実測 彩度0.467/輝度0.243は"
    "janetto中央値0.34/0.41と比べて彩度+37%濃く輝度-41%暗い。"
    "材料を渡しても寄らなかった実績があるので候補を比較表で置く: "
    "(A)haze+white/teal=sat0.95-1.00/contrast0.98-1.02、最も淡く明るい。"
    "(B)sun+white/gold=sat0.98-1.03、明るい暖色。"
    "(C)greencut+teal/white=sat0.95-1.02、淡い青緑。"
    "(D)warm系=sat1.05以上、濃く暗い側(montage_42の姿)。"
    "通常shotのsaturation/contrast数値そのものが土台を決めるので、"
    "lut名だけでなく数値も候補表の範囲で判断すること。"
    "濃く暗い土台が曲に合うなら(D)でよい。シネマ枠と一貫した"
    "土台は維持し、色相の跳ねはclimax/finaleだけ、という構造は不変。")
MOTION_TARGET_TEXT = (
    "- 動き量材料（janetto最新30本実測、判断はAI、無視してよい）: "
    "フレーム差分動き量 janetto中央値0.118（p90 0.15）、"
    "最新montage_42は0.050でjanettoの半分以下。0.118級は目標材料であり必須ではない。"
    "具体策の例: wide静止で終わらせず寄り/引きの振幅を大きく、"
    "orbit sweepや高さ変化で視点を動かす、kill前後で"
    "speed_ramp_fast/slowの差を大きく振る、climaxで"
    "push_in/pull_backを切り替える。静かな場面は静かでよい。"
    "山場材料（判断はAI、強制なし）: climax/finaleだけ"
    "cameraを低角度push_inやorbit sweepに振り、speedは"
    "kill直前slow(0.4-0.7)→kill瞬間fast(1.3-2.0)の差、"
    "色は土台と違う支配色相を1shotだけ、技法は未使用の"
    "fx/cam/spd系を山場に集中させると差が立つ。"
    "通常shotは土台の色・速度・カメラを保ち、山場との"
    "対比を作る。曲や場面に合わなければ無視してよい。")


# fix167 camera allocation material (Aimin 2026-12-22
# 「全部して」C): shot-role camera candidates + usage
# history + janetto unit-shot statistics, given to the
# director AI as reference material only.  The program
# never forces a camera; diversity re-questioning and
# WARN-accept-AI-judgment behaviour are unchanged, and
# monotony by genuine AI judgment remains acceptable.
CAMERA_ALLOCATION_TEXT = (
    "- カメラ配分材料（判断はAI、強制なし、無視してよい）: "
    "役割候補の例: 導入=intro wide（ワイドで位置関係を見せる）、"
    "中盤=low-angle/orbit（低角度・回り込みで視点を変える）、"
    "山場=push-in（寄り+俯角低下でVFX発光を見せる）、"
    "フィナーレ=hold/pull-back（余韻）。これは候補であり、"
    "曲・場面・キル内容に合わせて自由に配分・無視してよい。"
    "janetto単位ショット統計（1,706件、尺は長尺参考・実行指示ではない）: "
    "ピーク位置中央値0.75、寄りは山場だけ+20-35%/s・1-2.5s、"
    "俯角56→20°、ワイド追走が基本で占有5-12%。"
    "同じpreset/viewpointの連続は単調に見えやすいが、"
    "意図があるなら同じでもよい。配分判断はあなたがする。")


# fix170 janetto spec v3.1 material (Aimin 2026-12-22
# 23:43): full measured spec (836 posts enumerated, 830
# videos analysed, 438 valid LoL edits) presented compactly
# as AI-choice material/candidates only.  Never forced
# presets or program-chosen camera; monotony by genuine
# AI judgment remains acceptable.  Kept compact on purpose
# (generation-time item B): ~700 chars, not the 11.4KB spec.
# fix171: champion/skin dictionary material for this
# generation only (set from cfg in build_global_prompt;
# per-shot prompts reuse it).  Material only, AI decides.
_CHAMPION_MATERIAL_TEXT = ""


def _champion_material_from_cfg(cfg):
    global _CHAMPION_MATERIAL_TEXT
    cfg = cfg if isinstance(cfg, dict) else {}
    try:
        from . import champion_dict as _cd
    except Exception:
        try:
            import champion_dict as _cd  # type: ignore
        except Exception as _exc:
            _except_log("champion_material_import", _exc,
                        once=True)
            _CHAMPION_MATERIAL_TEXT = ""
            return ""
    _CHAMPION_MATERIAL_TEXT = _cd.champion_material_text(
        cfg.get("protagonist_champion"),
        cfg.get("protagonist_skin_name"),
        cfg.get("protagonist_skin_id"))
    return _CHAMPION_MATERIAL_TEXT


JANETTO_SPEC_V31_TEXT = (
    "- janetto spec v3.1実測材料（判断はAI、強制なし、"
    "無視してよい。数値は候補の目安）: 核は効果盛りでなく"
    "カメラと色の対比。普段ワイド（占有4-8%・俯角50-65°・"
    "全体の50-70%）で位置関係を見せ、スキル/キルの山場だけ"
    "寄る（占有15-25%・通常ピーク10-22%・俯角25-40°）か"
    "色相を転ばせ、終わったら引いて結果を見せる。"
    "hero/flash級（占有25-50%・俯角15-30°）はウルト瞬間か"
    "最終決定的1shotだけ、通常1動画1回。カメラはほぼ常に"
    "動き、平行移動中央値8.1%幅/s、回り込み見かけ角速度"
    "中央値2.1°/s（四分位0.8-3.9、目安上限2.5°/s）、"
    "逆回転・高速回転なし。山場の寄り+20-35%/sを1-2.5s"
    "（8%→18%を2s、6%→15%を3sが実物。6%→25%を1-2sは"
    "速すぎ）、引き-20〜-47%/s、寄りと俯角低下は連動"
    "（俯角基準56°→寄りで20°級）。寄りゼロ+放射ブラー/"
    "発光1発も現在主流（寄りゼロ率33-53%、長尺・集団戦・"
    "長射程・サポートは寄らないことが多い）。強調の優先順: "
    "寄り>スキルVFX自体の発光>周辺ブラー/DoF>白フラッシュ/"
    "放射ズームブラー。全面色転びは山場マーカー、"
    "1shot=支配色相1つ。キル文字なし・HUDなし・HPバーのみ。"
    "色: 茶/砂地面は低彩度に沈め、ティール/シアンの川・空・"
    "スキル光は高彩度維持、白霧/ビネットで黒を持ち上げる。"
    "一貫した淡い土台+山場だけ色相跳ね。撮影実測: FOV40固定、"
    "寄り引きはズームでなくカメラ位置移動、Near Clip 50/"
    "Far Clip 24250、主役距離DoF+深度/高さ霧。"
    "プリセット候補16（名前は候補ラベル。camera_presetは"
    "既存presetから選び、対応する動きを viewpoint/角度で"
    "表現してよい）: janetto_wide_track, janetto_wide_only, "
    "janetto_push_in, janetto_mid_peak, janetto_opening_hook, "
    "janetto_hero_pullback, janetto_ult_punch, "
    "janetto_blur_punch, janetto_multikill_punch, "
    "janetto_finale_close_section, janetto_medium_fixed, "
    "janetto_hero_linger, janetto_recall_linger, "
    "janetto_fade_out, janetto_dof_follow, "
    "janetto_color_warm_fog。"
    "現行アプリは占有12-18%ワイド/25-35%キルでjanettoより"
    "寄っている。ワイド寄り・効果盛りなし・1戦闘1カットが"
    "janetto側の姿勢。採用するかは曲と場面であなたが判断。")



# fix178: compact per-shot material.  Full texts stay in the
# global prompt; per-shot prompts repeat them 9+ times and
# montage_42 shot prompts were 14.7-15.5k chars (ai ~80-100s
# per shot).  Same measured numbers, shorter framing.
JANETTO_TIER1_COMPACT = (
    "# janetto原則(要約): 1戦闘ワンカット/ワイド追走が基本・"
    "寄りは山場だけ(+20-35%/s・1-2.5s・俯角56→20°)。"
    "シェイク/文字/全面ブラー/白フラッシュ無し(neg_*明示)、"
    "山場はfx_*最低1個。色1ベース・差し色は山場だけ。"
    "何もしないも正当。キルはショット約75%位置。")
MOTION_TARGET_COMPACT = (
    "- 動き量材料(判断はAI): janetto中央値0.118、"
    "montage_42実測0.050で緩い。寄り/引き振幅・orbit sweep・"
    "高さ変化・kill前後speed差・climaxでpush/pull切替が候補。"
    "静かな場面は静かでよい。")
JANETTO_SPEC_COMPACT = (
    "- janetto spec要約(判断はAI): 普段ワイド占有4-8%・"
    "俯角50-65°、山場だけ占有15-25%・俯角25-40°へ寄るか"
    "色相転ばせ、終わったら引く。hero級25-50%は1動画1回。"
    "回り込み中央値2.1°/s、寄り+20-35%/s、引き-20〜-47%/s。"
    "強調優先: 寄り>VFX発光>ブラー/DoF>白フラッシュ。")

def camera_allocation_material(prev_choices, index, n):
    """fix167: dynamic camera usage history as AI material.

    Measurement/presentation of past AI choices only; the
    next choice remains entirely the AI's.
    """
    prev = [c for c in (prev_choices or [])
            if isinstance(c, dict)]
    presets = {}
    combos = {}
    for c in prev:
        p = c.get("camera_preset")
        if p:
            presets[p] = presets.get(p, 0) + 1
        key = "->".join(c.get("viewpoint_sequence") or [])
        if key:
            combos[key] = combos.get(key, 0) + 1
    if index == 0:
        role_candidates = ("導入候補3案: wide_establish / "
                           "high_crane→push_in / orbit_left")
    elif index >= max(0, n - 1):
        role_candidates = ("フィナーレ候補3案: push_in山場 / "
                           "pull_back余韻 / low_hero決め画")
    elif index >= max(1, int(n * 0.7)):
        role_candidates = ("山場候補3案: push_in / low_hero / "
                           "close_quarter")
    else:
        role_candidates = ("中盤候補3案: orbit_left / "
                           "high_crane / pull_back→push_in")
    # fix200: direction coverage history as AI material.
    _dirs = {}
    for c in prev:
        _by = c.get("camera_base_yaw_deg")
        if isinstance(_by, (int, float)):
            _bucket = int(round(float(_by) / 45.0)) * 45
            _bucket = ((_bucket + 180) % 360) - 180
            if _bucket == -180:
                _bucket = 180
            _dirs[_bucket] = _dirs.get(_bucket, 0) + 1
    dir_text = ", ".join(
        f"{k}度x{v}" for k, v in sorted(_dirs.items())) or "なし"
    unused_dirs = [d for d in (0, 45, 90, 135, 180, -135, -90, -45)
                   if not _dirs.get(d)]
    preset_text = ", ".join(
        f"{k}x{v}" for k, v in sorted(
            presets.items(), key=lambda kv: -kv[1])) or "なし"
    combo_text = ", ".join(
        f"{k}x{v}" for k, v in sorted(
            combos.items(), key=lambda kv: -kv[1])) or "なし"
    total_prev = max(1, len(prev))
    share_text = ", ".join(
        f"{k}x{v}({v / total_prev:.0%})" for k, v in sorted(
            presets.items(), key=lambda kv: -kv[1])) or "なし"
    unused = [t for t in CAMERA_PRESET_NAMES
              if not presets.get(t)]
    dominant = max(presets.items(), key=lambda kv: kv[1],
                   default=(None, 0))
    dom_note = ""
    if dominant[0] and dominant[1] >= 3 and \
            dominant[1] / total_prev >= 0.4:
        dom_note = (
            f"注意材料: {dominant[0]}が既に"
            f"{dominant[1]}/{len(prev)}shot"
            f"({dominant[1] / total_prev:.0%})を占める。"
            f"montage_42はorbit_right 6/9で単調だった実績。"
            f"意図があるなら続けてよいが、未使用preset "
            f"{unused} や役割候補から替える判断も材料として置く。")
    return (
        f"- カメラ配分（材料、判断はAI）: 位置={index + 1}/{n} "
        f"{role_candidates}。preset使用: {share_text}。"
        f"未使用preset: {unused or 'なし'}。"
        f"viewpoint組み合わせ: {combo_text}。"
        f"撮影方向履歴: {dir_text}。未使用方向: "
        f"{unused_dirs or 'なし'}（0=青側、±90=真横、"
        f"180=赤側。全方向可、同じ方向ばかりは単調）"
        f"{dom_note}")


def fix238_material(prev_choices, index, n):
    """fix238 (montage_59 evaluation): close-up / wide-run /
    technique-bias material.  59 had close framing only
    ~10s of 60s and dominant high wide shots.  Material
    only: no quota, no gate, AI decides every shot."""
    prev=[c for c in (prev_choices or []) if isinstance(c,dict)]
    occ=[float(c["subject_occupancy_target_pct"]) for c in prev
         if _is_number(c.get("subject_occupancy_target_pct"))]
    close=sum(1 for v in occ if v>=15)
    wide=sum(1 for v in occ if v<10)
    run=0
    for v in reversed(occ):
        if v<10: run+=1
        else: break
    pitches=[float(c["camera_pitch_deg"]) for c in prev
             if _is_number(c.get("camera_pitch_deg"))]
    high=sum(1 for v in pitches if v>=50)
    presets={}
    for c in prev:
        if c.get("camera_preset"):
            presets[c["camera_preset"]]=presets.get(c["camera_preset"],0)+1
    top=", ".join(f"{k}x{v}" for k,v in sorted(
        presets.items(),key=lambda kv:-kv[1])[:4]) or "なし"
    return (
        "- fix238寄り/偏り(判断はAI、強制・合否なし): "
        "占有 ワイド4-8/通常10-18/寄り15-25/"
        "hero25-50%。"
        f"既出{len(prev)}中 寄り(15%以上){close}・"
        f"ワイド(10%未満){wide}・俯瞰pitch50度以上{high}・"
        f"直前ワイド連続{run}。59は寄り約10秒/60秒で俯瞰が"
        "長く記録に見えた。山場は寄り、位置関係はワイド。"
        f"preset上位={top}。繰り返しも意図あれば正当")


def _kill_xy(kill):
    pos = (kill or {}).get("position") if isinstance(kill, dict) else None
    if isinstance(pos, dict):
        x, y = pos.get("x"), pos.get("y")
    elif isinstance(pos, (list, tuple)) and len(pos) >= 2:
        x, y = pos[0], pos[1]
    else:
        return None
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y)):
        return None
    return x, y


def camera_direction_material(kill, index, n, erow=None, ctx=None,
                              prev_kill=None):
    """fix201: per-direction meaning material for base-yaw choice.

    DeepSeek camera consultation 2026-12-23: coverage history alone
    gives the AI no reason to pick a direction.  This computes
    material only -- map position/zone, movement/skillshot summary,
    map-edge occlusion risk per 45-degree direction (geometric
    estimate from kill position, score not exclusion), and finale
    importance.  The program never forces a direction.
    """
    kill = kill if isinstance(kill, dict) else {}
    erow = erow if isinstance(erow, dict) else {}
    ctx = ctx if isinstance(ctx, dict) else {}
    xy = _kill_xy(kill)
    if xy:
        x, y = xy
        # Summoner's Rift approx 0..15000 both axes, blue SW red NE.
        if abs(x - y) < 2200:
            zone = "ミッド/川付近"
        elif x < 3500 and y > 3500:
            zone = "トップ側"
        elif y < 3500 and x > 3500:
            zone = "ボット側"
        elif x < 7500 and y < 7500:
            zone = "青側ジャングル/自陣寄り"
        elif x > 7500 and y > 7500:
            zone = "赤側ジャングル/敵陣寄り"
        else:
            zone = "ジャングル/川"
        pos_text = f"キル位置=({x:.0f},{y:.0f}) {zone}"
        # Camera placement direction for base yaw: 0 = blue side
        # (SW of target), rotating CCW.  Edge risk rises when the
        # camera would sit near/outside the map boundary (terrain
        # burial / empty background risk).  Estimate, not a ban.
        risks = []
        for deg in (0, 45, 90, 135, 180, -135, -90, -45):
            ang = math.radians(225 + deg)
            dx, dy = math.cos(ang), math.sin(ang)
            dists = []
            if dx > 1e-6:
                dists.append((15000 - x) / dx)
            elif dx < -1e-6:
                dists.append((0 - x) / dx)
            if dy > 1e-6:
                dists.append((15000 - y) / dy)
            elif dy < -1e-6:
                dists.append((0 - y) / dy)
            edge = min(dists) if dists else 15000.0
            risk = max(0.0, min(1.0, 1.0 - edge / 4500.0))
            risks.append(f"{deg}度:端リスク{risk:.0%}")
        occ_text = "方向別マップ端/遮蔽リスク推定 " + " ".join(risks)
        # fix238: name the risky vs safer directions so the
        # AI can choose an angle that foreground trees/rocks
        # (montage_59 36-47s) do not block. Material only.
        _pairs = []
        for _r in risks:
            _d, _, _v = _r.partition("度:端リスク")
            try:
                _pairs.append((int(_d), int(_v.rstrip("%"))))
            except ValueError:
                pass
        _risky = [d for d, v in _pairs if v >= 50]
        _safer = [d for d, v in _pairs if v < 25]
        occ_text += (
            f"。前景遮蔽リスク高方向={_risky or 'なし'}"
            f"低方向={_safer or 'なし'}方向選択はAI")
    else:
        pos_text = "キル位置=未取得"
        occ_text = ("方向別マップ端/遮蔽リスク=位置未取得のため"
                    "推定不可（地形に埋まる方向は避ける判断材料なし）")
    prev_xy = _kill_xy(prev_kill)
    if xy and prev_xy:
        mx, my = xy[0] - prev_xy[0], xy[1] - prev_xy[1]
        move = math.degrees(math.atan2(my, mx)) if (mx or my) else 0.0
        move_text = (f"前キル位置からの移動方向={move:.0f}度"
                     f"（マップ方位、距離{math.hypot(mx, my):.0f}）")
    else:
        move_text = "移動/向き=未取得"
    multi = max(1, int(_finite(kill.get("multi_kill_count"), 1)))
    group = erow.get("group_kill_positions") or []
    group_n = len(group) if isinstance(group, list) else 1
    rel = (index / max(1, n - 1)) if n > 1 else 1.0
    energy = _finite(ctx.get("energy_at"), None)
    importance = 0.45 * rel + 0.20 * min(1.0, (multi - 1) / 2.0) \
        + 0.15 * min(1.0, (group_n - 1) / 2.0) \
        + (0.20 * energy if energy is not None else 0.10)
    if index >= n - 1:
        importance = max(importance, 0.9)
    importance = max(0.0, min(1.0, importance))
    role = ("フィナーレ" if index >= n - 1 else
            "山場寄り" if importance >= 0.65 else
            "導入" if index == 0 else "つなぎ/中盤")
    return (
        f"- カメラ方向材料（材料のみ）: {pos_text}、{move_text}、"
        f"skillshot={bool(kill.get('skillshot'))}、"
        f"multi_kill={multi}、グループ{group_n}キル。"
        f"{occ_text}。フィナーレ重要度={importance:.2f}。"
        "軌道は真横±90で長く見え、視線と重なると短く見える。"
        "方向はあなたが決める")


NEG_CATALOG_TEXT = (
    "# 使わない技法 neg_*（techniquesの上限6とは別枠）\n"
    + "\n".join(f"- {t}: {NEG_DESCRIPTIONS[t]}"
                for t in NEG_TECHNIQUES)
    + "\n全体の姿勢はneg_profile（必須宣言、最大4個。本当に使わないものだけ選ぶ。全宣言は演出を殺す、"
      "空リスト=インパクト型で正当）、ショット個別は"
      "neg（任意、最大4個）。有効な宣言は両方の和集合。"
      "宣言と矛盾するtechniques/フィールドは名前付き"
      "訂正になる（例: neg_no_shakeならshake系id禁止・"
      "shake=0、neg_no_extra_fxはfx_*最大1個まで、"
      "neg_no_flashはflash/bloom系だけ禁止、neg_no_xfadeなら"
      "transition_seconds<=0.05、neg_no_rapid_cutなら"
      "shot_group合計8秒以上）。どちらかを強制はしない。"
      "宣言しない=抑制を選ばなかった、という判断")

# fix131 few-shot: techniques and neg are separate fields.
# fix138: rotate one example per shot (all three every time
# anchored wide_establish/col_cool_blue in montage_27 and
# cost ~250 est. tokens of the shot budget).
NEG_FEW_SHOT_EXAMPLES = (
    '- build（energy中、ワイド追走）: techniques='
    '["wide_establish","col_cool_blue"] neg='
    '["neg_no_shake","neg_no_flash"] 理由: 戦闘開始、'
    '広く見せて状況を読ませる',
    '- climax（山場）: techniques=["cam_push_in_slow",'
    '"low_hero","skill_glow","fx_chromatic_burst"] neg='
    '["neg_no_shake","neg_no_flash"] 理由: 寄り+俯角低下'
    '+VFX発光+chromatic、白フラッシュとシェイクは無し',
    '- finale（余韻）: techniques=["cam_decisive_hold",'
    '"col_low_saturation_aftermath"] neg='
    '["neg_no_repush"] 理由: 決め画保持、'
    '寄り直さず低彩度で終わる',
    '- drop（ドロップ）: techniques=["cam_crane_down",'
    '"lut_warm","spd_slow_kill"] neg='
    '["neg_no_kill_text","neg_no_xfade"] 理由: 降下+暖色'
    '転び+キルだけスロー、カットは硬く',
)
NEG_FEW_SHOT = ("# 選択例（janetto型。techniquesとnegは"
                "別フィールド）\n"
                + "\n".join(NEG_FEW_SHOT_EXAMPLES[:3]))


def neg_few_shot(index=0):
    ex = NEG_FEW_SHOT_EXAMPLES[
        int(index) % len(NEG_FEW_SHOT_EXAMPLES)]
    return "# 選択例（写さず場面で選ぶ）\n" + ex


_TIER2_BY_SECTION = {
    "intro": "cam_hold_still/wide_establish/neg_no_repush/"
             "col_low_saturation_aftermath",
    "outro": "cam_hold_still/cam_decisive_hold/neg_no_repush/"
             "col_low_saturation_aftermath",
    "build": "wide_establish/cam_orbit_accel/fx_skill_color_wash/"
             "neg_no_shake",
    "climax": "cam_push_in_slow/low_hero/skill_glow/"
              "fx_chromatic_burst（空が映る構図なら白い空背景）",
    "drop": "cam_push_in_fast/skill_glow/neg_no_flash",
    "high": "cam_push_in_slow/skill_glow/fx_edge_pop",
    "quiet": "wide_establish/cam_hold_still/neg_no_shake",
    "afterglow": "cam_pull_back_slow/neg_no_repush/"
                 "col_low_saturation_aftermath",
    "mid": "wide_establish/cam_follow_lag/fx_skill_aura",
}


def tier2_candidates(section_key):
    """fix131 Tier2: section-filtered candidate line."""
    cands = _TIER2_BY_SECTION.get(
        section_key, _TIER2_BY_SECTION["mid"])
    return (f"# Tier2候補（{section_key}）: {cands}。"
            "全カタログ可、まず候補とneg_*を検討")


KILL_EFFECT_SYSTEMS = {
    "flash": "light", "bloom_burst": "light",
    "light_streak": "light", "ca_pulse": "lens",
    "lens_barrel": "lens", "lens_pincushion": "lens",
    "perspective_tilt": "lens", "rotate_tilt": "lens",
    "edge_pop": "spatial", "radial_blur": "spatial",
    "zoom_punch": "spatial", "afterimage": "temporal",
    "monochrome_flash": "color", "color_invert": "color",
    "none": "none",
}
DISTANCE_BAND_RANGES = {"close": (DISTANCE_MULT_RANGE[0], 1.0),
                        "mid": (1.0, 1.2),
                        "far": (1.2, DISTANCE_MULT_RANGE[1])}
PITCH_BAND_RANGES = {"low": (PITCH_MIN_DEG, 35.0),
                     "mid": (35.0, 50.0),
                     "high": (50.0, PITCH_MAX_DEG)}

# fix116 (Aimin): the AI may not know the executable technique
# vocabulary.  Present the catalog as AI choices at the first
# decision; the program never attaches these on its own.

# fix121: new catalog ids must actually be selected and executed.
# Old ids/fields coexist (Aimin: new must work, old may stay);
# render maps these technique ids to the kill-window effect.
NEW_TECHNIQUE_PREFIXES = ("cam_", "fx_", "col_", "spd_", "tr_", "aud_")
TECHNIQUE_KILL_EFFECT = {
    "fx_lens_barrel": "lens_barrel",
    "fx_lens_pincushion": "lens_pincushion",
    "fx_edge_pop": "edge_pop",
    "fx_monochrome_flash": "monochrome_flash",
    "fx_color_invert": "color_invert",
    "fx_light_streak": "light_streak",
    "fx_afterimage": "afterimage",
    "fx_radial_blur": "radial_blur",
    "fx_perspective_tilt": "perspective_tilt",
    "fx_rotate_tilt": "rotate_tilt",
    "fx_chromatic_aberration": "ca_pulse",
    "chromatic_aberration": "ca_pulse",
    "fx_glow_soft": "bloom_burst",
    "bloom_glow": "bloom_burst",
    "flash_white": "flash",
    "zoom_punch_fx": "zoom_punch",
    # fix130: plain-name ids execute as the kill effect they
    # name (were labels: declared effect won instead)
    "flash": "flash",
    "bloom": "bloom_burst",
    "zoom_punch": "zoom_punch",
}

def technique_kill_effect(techniques):
    """First executable kill-window effect named by techniques."""
    for t in techniques or []:
        if t in TECHNIQUE_KILL_EFFECT:
            return TECHNIQUE_KILL_EFFECT[t]
    return None


def effective_kill_effects(techniques, declared=None):
    """fix130 shared contract: effects that actually render.

    montage_26 audit: declared zoom_punch 8/9 but effective
    radial_blur 6/9, because the first TECHNIQUE_KILL_EFFECT
    id in techniques wins in render while diversity scored
    the declared field.  Returns mapped effect names in
    technique order (deduped, max 2 -- validation names >2
    mapped ids as a correction violation, so the cap here is
    only a safety bound); when no technique maps, the
    declared kill_effect is the effective one.  Render
    executes this list; diversity/correction/metrics score
    this list, never the declared field alone."""
    out = []
    for t in techniques or []:
        eff = TECHNIQUE_KILL_EFFECT.get(t)
        if eff and eff not in out:
            out.append(eff)
        if len(out) >= 2:
            break
    if out:
        return out
    if declared in VALID_KILL_EFFECTS:
        return [declared]
    return []


def _row_declared_kill_effect(row):
    if not isinstance(row, dict):
        return None
    return row.get("kill_effect") or row.get("ai_kill_effect")


def _row_techniques(row):
    if not isinstance(row, dict):
        return []
    tech = row.get("techniques")
    if not isinstance(tech, list):
        tech = row.get("ai_techniques")
    return tech if isinstance(tech, list) else []


def _row_effective_kill_effects(row):
    return effective_kill_effects(
        _row_techniques(row), _row_declared_kill_effect(row))


def derive_camera_kill_moment(row, from_preset=False):
    """fix130 old-cache/old-plan compat: derive the kill-
    moment camera choice ONLY from an explicit kill-camera /
    shake technique the AI already named (never invent one).
    Returns None when nothing was named -- then the field is
    a named correction violation, hold included as a choice
    the AI must state."""
    if not isinstance(row, dict):
        return None
    named = [t for t in _row_techniques(row)
             if t in KILL_CAMERA_TECHNIQUES]
    if not named and from_preset:
        # old-cache only: preset the AI already chose maps to
        # the matching kill-moment move (logged via _derived)
        _preset_map = {
            "push_in": "cam_push_in_slow",
            "pull_back": "cam_pull_back_slow",
            "orbit_left": "cam_orbit_accel",
            "orbit_right": "cam_orbit_accel",
            "high_crane": "cam_crane_up",
            "low_hero": "cam_tilt_up",
            "wide_establish": "cam_hold_still",
            "close_quarter": "cam_hold_still",
        }
        _primary = _preset_map.get(row.get("camera_preset"))
        if _primary:
            named = [_primary]
    if not named:
        return None
    intensity = row.get("shake_intensity")
    if intensity not in VALID_SHAKE_INTENSITIES:
        intensity = "medium"
    return {
        "primary_technique": named[0],
        "secondary_technique": named[1] if len(named) > 1
        else None,
        "intensity": intensity,
        "timing": "at",
        "_derived": True,
    }


def _row_camera_kill_moment(row):
    if not isinstance(row, dict):
        return None
    ckm = row.get("camera_kill_moment")
    if isinstance(ckm, dict):
        return ckm
    ckm = row.get("ai_camera_kill_moment")
    return ckm if isinstance(ckm, dict) else None


def _row_kill_camera_techniques(row):
    """Effective kill-moment camera ids: primary+secondary
    from camera_kill_moment, else named techniques (old)."""
    ckm = _row_camera_kill_moment(row)
    if ckm:
        return [t for t in (ckm.get("primary_technique"),
                            ckm.get("secondary_technique"))
                if t in KILL_CAMERA_TECHNIQUES]
    return [t for t in _row_techniques(row)
            if t in KILL_CAMERA_TECHNIQUES]


def _has_camera_kill_moment_data(rows, explicit_only=False):
    """True when a plan actually carries kill-moment camera
    data.  explicit_only=True ignores program-derived
    (_derived) entries unless the AI also named a kill-camera
    technique itself: old-style answers (preset/techniques
    only, ckm derived for compat) keep the old gates, while
    a real plan -- where the prompt requires an explicit
    camera_kill_moment -- gets the camera diversity gates."""
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        if any(t in KILL_CAMERA_TECHNIQUES
               for t in _row_techniques(r)):
            return True
        ckm = _row_camera_kill_moment(r)
        if ckm and not (explicit_only
                        and ckm.get("_derived")):
            return True
    return False


def camera_kill_moment_problems(row):
    """Named problems for one shot's camera_kill_moment.
    Missing-but-derivable (old plan) is not a problem here;
    missing_required_ai_fields derives + flags it."""
    if not isinstance(row, dict):
        return ["camera_kill_moment"]
    ckm = row.get("camera_kill_moment")
    if not isinstance(ckm, dict):
        return ([] if derive_camera_kill_moment(row)
                else ["camera_kill_moment"])
    problems = []
    primary = ckm.get("primary_technique")
    if primary not in KILL_CAMERA_TECHNIQUES:
        problems.append("camera_kill_moment.primary_technique")
    secondary = ckm.get("secondary_technique")
    if secondary is not None and (
            secondary not in KILL_CAMERA_TECHNIQUES
            or secondary == primary):
        problems.append(
            "camera_kill_moment.secondary_technique")
    if ckm.get("intensity") not in VALID_SHAKE_INTENSITIES:
        problems.append("camera_kill_moment.intensity")
    if ckm.get("timing") not in VALID_KILL_CAMERA_TIMINGS:
        problems.append("camera_kill_moment.timing")
    if primary in KILL_CAMERA_HOLD_TECHNIQUES and (
            secondary in SHAKE_TECHNIQUES):
        problems.append(
            "camera_kill_moment.hold_shake_conflict")
    if primary in SHAKE_TECHNIQUES and (
            secondary in KILL_CAMERA_HOLD_TECHNIQUES):
        problems.append(
            "camera_kill_moment.hold_shake_conflict")
    return problems

# fix130: 1-line "when it works" description for EVERY catalog
# id (critic imports this; compact catalog shows them all, so
# the AI picks by effect, not by id name alone -- fix127 ids
# sat unused at the tail of an id-only list in montage_26).
TECHNIQUE_DESCRIPTIONS = {
    "orbit": "右回り込みで戦闘の位置関係を見せる導入・通常キル",
    "push_in_cam": "寄って山場を作るスキル/キル直前",
    "pull_back_cam": "引いて結果と余韻を見せるキル後",
    "low_angle": "低位置で主人公を大きく見せる山場",
    "high_crane_cam": "俯瞰で全体を見せる導入・フィナーレ",
    "close_quarter_cam": "密着寄りでスキルVFXを見せる近接戦",
    "wide_establish_cam": "引きで状況説明する導入・静かな区間",
    "viewpoint_switch": "1ショット内で視点切替。camera_jumps="
                        "別角度へ飛ぶ切替",
    "capture_passes": "複数パターン撮りcriticが選ぶ山場",
    "height_rising": "高さが上がり解放感を出す終盤",
    "height_falling": "高さが下がり緊張を高める接近",
    "orbit_left": "左回り込みで斜めから追う通常キル",
    "orbit_right": "右回り込みで斜めから追う通常キル",
    "wide_establish": "ワイド追走・占有5-12%で2人と戦闘を読ませる導入",
    "push_in": "緩やかに寄るスキル発動・山場",
    "pull_back": "引いて余韻を残すキル後・終盤",
    "high_crane": "俯瞰へ上がるフィナーレ・全体把握",
    "low_hero": "低俯角pitch20-30°・占有25-50%で決め画にする山場",
    "speed_ramp_fast": "キル前を加速し勢いを付ける接近",
    "speed_ramp_slow": "キル瞬間をスローで見せる決め所",
    "beat_pulse": "ビートで画が弾むドロップ・山場",
    "skillshot_emphasis": "スキル発光を強めるスキルショット",
    "zoom_punch": "キルで一瞬ズームが弾む近接キル",
    "shake": "キル衝撃の減衰振動を足す打撃キル",
    "bloom": "光が滲むスキル/スキンVFXの山場",
    "flash_white": "白フラッシュで切る強いキル瞬間",
    "fade_out": "黒へ落として締める区切り・終盤",
    "fade_in": "フェードで開く導入・静かな入り",
    "orbit_cam": "右回り込みで追走する移動戦",
    "push_cam": "寄って圧をかける接近・山場",
    "crane_cam": "俯瞰クレーンで全体を見せる終盤",
    "close_cam": "寄りで表情級に迫る近接キル",
    "wide_cam": "引きで位置関係を見せる静かな区間",
    "cross_dissolve": "溶ける遷移で時間を繋ぐ静かな繋ぎ",
    "fade_black": "黒落ちで区切るフィナーレ前",
    "fade_white": "白落ちで飛ばす明るい転換",
    "wipe": "左ワイプで勢いよく場面転換",
    "slide": "左スライドで流れるように繋ぐ",
    "zoom_transition": "ズームで吸い込まれる転換・山場入り",
    "glitch_pixelize": "ピクセル化で崩す電子的転換",
    "circle_open": "円が開いて見せる導入・転換",
    "blur_transition": "ブラーでぼかして繋ぐ柔らかい転換",
    "speed_up": "接近を加速し勢いを付ける移動",
    "slow_motion": "全体を緩め余韻を作る決め所",
    "hit_stop": "キルで一瞬止まる打撃の間",
    "punch_in": "一瞬寄るパンチで衝撃を強調",
    "lut_warm": "暖色LUTで夕景・フィナーレの温度",
    "lut_greencut": "緑を抑え肌とスキル色を残す通常",
    "lut_sun": "陽光LUTで明るく派手なスキル戦",
    "lut_haze": "白霧LUTで明るく淡く低彩度、janetto土台候補",
    "saturation_boost": "彩度を上げスキル色を立てる山場",
    "contrast_boost": "コントラストで締める決め画",
    "cinema_bars": "上下黒帯で映画的に締めるフィナーレ",
    "flash": "キル瞬間の閃光で衝撃を示す",
    "chromatic_aberration": "色収差の割れで衝撃を示す着弾",
    "bloom_glow": "発光の滲みでスキル光を広げる",
    "zoom_punch_fx": "ズームパンチでキルを弾ませる",
    "shake_fx": "シェイクで打撃感を足す近接キル",
    "motion_blur_fx": "モーションブラーで速度感を出す移動",
    "skill_glow": "スキル色の発光で発動を強調",
    "beat_pulse_fx": "ビート脈動で音ハメするドロップ",
    "sfx_ducking": "ゲーム音でBGMを下げ衝撃を通す",
    "fade_in_out": "音のフェードで開閉を滑らかにする",
    "bgm_balance": "BGMとゲーム音の均衡を取る通常",
    "cam_crane_up": "昇りクレーンで解放する終盤",
    "cam_crane_down": "降りクレーンで迫る山場入り",
    "cam_whip_pan": "高速パンで視点を振る転換・追撃",
    "cam_dolly_zoom": "寄り+パンチで背景が伸びる不穏な山場",
    "cam_orbit_sweep": "左右へ大きく回り込むマルチキル",
    "cam_push_quick": "素早く寄るスキル発動の瞬間",
    "fx_chromatic_aberration": "色収差パルスで着弾を割る",
    "fx_lens_barrel": "樽型歪みで空間が膨らむ衝撃",
    "fx_lens_pincushion": "糸巻き歪みで中心へ集中させる",
    "fx_perspective_tilt": "遠近歪みで画が傾く不安定な山場",
    "fx_rotate_tilt": "回転傾きで斬撃の勢いを示す",
    "fx_edge_pop": "輪郭強調でキャラを立てるキル瞬間",
    "fx_afterimage": "残像で高速移動・連撃を見せる",
    "fx_freeze_frame": "時間停止風に止める決め瞬間",
    "fx_color_invert": "色反転の高リスク一発・連続禁止",
    "fx_monochrome_flash": "白黒閃光で締める高リスク一発",
    "fx_light_streak": "光線が走るスキル・フィナーレ",
    "fx_radial_blur": "放射ブラー中心保護sigma2.0・±0.15s・"
                      "ブラー層最大2、寄り無し山場の1発",
    "fx_directional_shake": "斬撃方向へ揺れる近接打撃",
    "fx_glow_soft": "柔らかい発光でスキル光を包む",
    "fx_vignette": "周辺減光で中心へ視線を集める",
    "fx_shadow_lift": "黒を持ち上げ奥行きを出す暗部",
    "fx_directional_blur": "方向ブラーで速度の流れを見せる",
    "fx_sharpen_crisp": "シャープで輪郭を締める決め画",
    "fx_soft_focus": "柔らかいピントで余韻・静かな区間",
    "col_teal_orange": "ティール橙で映画的に分ける通常",
    "col_bleach_bypass": "低彩度高コントラストで硬く締める",
    "col_cool_blue": "青寄せで冷たい導入・静かな区間",
    "col_magenta_tint": "マゼンタ寄せで魔法色を立てる",
    "col_noir": "白黒寄せで締める重い決め所",
    "col_selective_saturation": "選択彩度でスキル色だけ立てる",
    "spd_hit_stop": "キルの間を深く止める打撃",
    "spd_ramp_up": "加速ランプで山場へ駆け上がる",
    "spd_ramp_down": "減速ランプで余韻へ落とす",
    "spd_slow_kill": "深いスローでキルを見せる山場",
    "tr_radial": "放射遷移で回りながら転換",
    "tr_zoomin": "ズームイン遷移で山場へ吸い込む",
    "tr_circleopen": "円開き遷移で導入・転換",
    "tr_smoothleft": "滑らかな左スライドで繋ぐ",
    "tr_fadewhite": "白フェードで明るく飛ばす",
    "tr_dissolve": "ディゾルブで時間を溶かす繋ぎ",
    "tr_pixelize": "ピクセル遷移で崩して繋ぐ",
    "tr_hblur": "水平ブラー遷移で柔らかく繋ぐ",
    "tr_cut": "ハードカットで鋭く切る転換（尺は実行範囲でAI判断）",
    "aud_impact_duck": "キルでBGMを下げ衝撃を通す",
    "aud_beat_pulse": "ビートで音圧が脈打つドロップ",
    "aud_fade_out_finale": "長い音フェードで締める終盤",
    "aud_crossfade_cut": "クロスフェードで音を繋ぐ転換",
    "fx_mosaic_character": "対象キャラ周囲だけモザイク・回数上限なし",
    "fx_pixel_dissolve": "キャラ周囲がピクセル化し溶ける消滅",
    "fx_skill_aura": "キャラ周囲が発光するスキル発動",
    "fx_skill_outline": "輪郭発光でキャラを立てる発動",
    "fx_skill_color_wash": "キャラ周囲だけスキル色が広がる",
    "fx_background_desat": "背景だけモノクロでキャラを立てる",
    "fx_depth_blur": "周辺/背景だけsigma9ぼかし中心キャラ保護のDoF風寄り",
    "fx_skill_impact_ring": "着弾点から光の輪が広がるスキル",
    "fx_speed_lines": "集中線で速度と衝撃を示す突進",
    "fx_chromatic_burst": "スキルで色収差が割れる着弾",
    "fx_impact_frame": "着弾瞬間の高コントラスト反転・連続禁止",
    "fx_skill_slow": "スキル発動を深いスローで見せる",
    "fx_skill_push": "スキルで一瞬寄る発動瞬間",
    "fx_pre_skill_darken": "発動前の溜め暗転で期待を作る",
    "fx_skill_anticipation_zoom": "発動前にじわっと寄る溜め",
    "fx_target_lock_reticle": "対象に照準マークで狙いを示す",
    "fx_time_dilation": "キル瞬間だけ時間が伸びる決め所",
    "fx_skill_release": "発動で一気に開放する爆発的瞬間",
    "fx_ground_ripple": "着弾で地面が波打つ重い一撃",
    "aud_skill_duck": "スキル拍でBGMを下げ発動を通す",
    "aud_skill_accent": "スキル拍でBGMを一瞬強調する",
    "shake_translate_x": "横揺れが効く横薙ぎ・ノックバック",
    "shake_translate_y": "縦揺れが効く叩き付け・落下衝撃",
    "shake_rotate_snap": "回転スナップが効く斬撃・回転技",
    "shake_sway": "緩い揺らぎが効く余韻・静かな山場",
    "shake_bass_pulse": "低音拍で弾むシェイクが効くドロップ",
    "fx_rgb_split": "RGB分離で電子的衝撃を示す着弾",
    "fx_anamorphic_streak": "横光線が走るスキル・フィナーレ",
    "fx_halation": "光の滲みで発光を包むスキル光",
    "col_duotone": "2色化で支配色相を決める山場",
    "col_split_tone": "影と光で色を分ける映画的通常",
    "fx_zoom_blur_center": "中心ズームブラーで吸い込むキル",
    "fx_silhouette_glow": "輪郭発光で姿を立てる暗部・逆光",
    "fx_shockwave": "衝撃波が広がる重い着弾・マルチキル",
    "fx_particle_burst": "粒子が弾けるスキル着弾・フィナーレ",
    "cam_push_in_fast": "速く寄る・山場/フィナーレの決め所",
    "cam_push_in_slow": "山場で加速して寄る+20-35%/s・1-2.5s、広い画から",
    "cam_push_in_after_kill": "キル後に寄って結果を見せる余韻",
    "cam_orbit_reverse": "回り込み反転・局面転換/追撃",
    "cam_orbit_accel": "回り込み加速・buildの勢い",
    "cam_hold_angle": "角度保持で距離だけ変える安定画",
    "cam_tilt_up": "見上げるチルト・低位置の山場",
    "cam_tilt_down": "見下ろすチルト・全体把握/終盤",
    "cam_pull_back_fast": "速く引いて全体を見せる転換",
    "cam_pull_back_slow": "緩く引く余韻・intro/outro",
    "cam_hold_still": "何もしない静止・決め画/寄ってる時",
    "cam_fov_narrow": "画角を狭め集中・広い画の山場",
    "cam_fov_wide": "画角を広げ状況を見せる導入/終盤",
    "cam_follow_lead": "追従先行で着地点を見せる突進",
    "cam_follow_lag": "追従遅れで流れを見せる移動戦",
    "cam_subject_size": "占有率を変え寄り引きの落差を作る",
    "cam_decisive_hold": "決め画を0.5-1.5s保持・シルエットを立てる山場",
    "col_low_saturation_aftermath": "彩度0.5-0.7・霧っぽい白で余韻を閉じる終盤",
    "zoom_approach_push": "接近終了に同期し速く寄り切る突進・ダッシュ",
    "zoom_snap_cut": "瞬間カットズームで衝撃を切る着弾・決め所",
    "zoom_slow_push": "緩く長く寄る緊張・静かな接近",
    "zoom_pull_back_reveal": "引いて全体と結果を見せる転換・余韻",
    "zoom_orbit": "回り込みながら寄り引きする移動戦",
    "zoom_dolly": "寄りと引きの落差で背景を伸ばす不穏な山場",
    "zoom_static_hold": "ズーム静止で決め画を保持する場面",
    "zoom_pull_then_push": "一度引いて溜めから一気に寄る反転",
}
# fix130 execution route for every catalog id.  Audit before:
# 50/135 executable (16 kill-effect-mapped + 13 extra-filter +
# 21 fix127), 85 labels.  Labels are execute-ified below by
# director-side mapping onto shot/output fields the render
# and filming already consume (see _apply_technique_field_
# effects); 3 ids that still cannot execute were removed
# (REMOVED_TECHNIQUES); shake/new-fx ids execute in render
# (both paths).  After: every id shown to the AI executes.
_TECHNIQUE_EXECUTION_GROUPS = {
    "render:kill_effect": tuple(TECHNIQUE_KILL_EFFECT),
    "render:extra_filter": (
        "fx_vignette", "fx_sharpen_crisp", "fx_soft_focus",
        "fx_shadow_lift", "fx_directional_blur",
        "fx_directional_shake", "fx_freeze_frame",
        "col_teal_orange", "col_cool_blue",
        "col_magenta_tint", "col_noir",
        "col_bleach_bypass", "col_selective_saturation",
        "col_low_saturation_aftermath"),
    "render:fix127": FIX127_TECHNIQUES,
    "render:fix130_shake": SHAKE_TECHNIQUES,
    "render:fix130_fx": tuple(
        t for t in FIX130_TECHNIQUES
        if t not in SHAKE_TECHNIQUES
        and not t.startswith("cam_")),
    "render:fix130_kill_camera": (
        "cam_push_in_fast", "cam_push_in_slow",
        "cam_push_in_after_kill", "cam_orbit_reverse",
        "cam_orbit_accel", "cam_hold_angle", "cam_tilt_up",
        "cam_tilt_down", "cam_pull_back_fast",
        "cam_pull_back_slow", "cam_hold_still",
        "cam_fov_narrow", "cam_fov_wide", "cam_follow_lead",
        "cam_follow_lag", "cam_subject_size"),
}
TECHNIQUE_EXECUTION = {}
for _route, _ids in _TECHNIQUE_EXECUTION_GROUPS.items():
    for _tid in _ids:
        TECHNIQUE_EXECUTION.setdefault(_tid, _route)
# Remaining ids execute via director field mapping; the route
# is filled in by _TECHNIQUE_FIELD_ROUTES below (defined with
# the mapping tables) -- see the completeness assert there.

# fix130 director-side field mapping for label ids: naming the
# technique executes it through fields filming/render already
# consume.  First camera-preset / transition / LUT technique
# in the AI's list wins (same precedence as kill effects);
# the prompt states this, so the choice stays the AI's.
TECHNIQUE_CAMERA_PRESET = {
    "orbit": "orbit_right", "orbit_cam": "orbit_right",
    "orbit_left": "orbit_left", "orbit_right": "orbit_right",
    "push_in_cam": "push_in", "push_cam": "push_in",
    "push_in": "push_in",
    "pull_back_cam": "pull_back", "pull_back": "pull_back",
    "low_angle": "low_hero", "low_hero": "low_hero",
    "high_crane_cam": "high_crane", "crane_cam": "high_crane",
    "high_crane": "high_crane",
    "close_quarter_cam": "close_quarter",
    "close_cam": "close_quarter",
    "wide_establish_cam": "wide_establish",
    "wide_cam": "wide_establish",
    "wide_establish": "wide_establish",
    "cam_crane_up": "high_crane",
    "cam_crane_down": "low_hero",
    "cam_push_quick": "push_in",
    "cam_push_in_fast": "push_in",
    "cam_push_in_slow": "push_in",
    "cam_pull_back_fast": "pull_back",
    "cam_pull_back_slow": "pull_back",
}
TECHNIQUE_TRANSITION = {
    "cross_dissolve": "dissolve", "tr_dissolve": "dissolve",
    "fade_black": "fadeblack", "fade_out": "fadeblack",
    "fade_white": "fadewhite", "tr_fadewhite": "fadewhite",
    "fade_in": "fade",
    "wipe": "wipeleft", "slide": "slideleft",
    "tr_smoothleft": "slideleft",
    "zoom_transition": "zoomin", "tr_zoomin": "zoomin",
    "glitch_pixelize": "pixelize", "tr_pixelize": "pixelize",
    "circle_open": "circleopen", "tr_circleopen": "circleopen",
    "blur_transition": "hblur", "tr_hblur": "hblur",
    "tr_radial": "radial",
    "aud_crossfade_cut": "dissolve",
}
TECHNIQUE_LUT = {
    "lut_warm": "warm", "lut_greencut": "greencut",
    "lut_sun": "sun", "lut_haze": "haze",
}
_TECHNIQUE_FIELD_ROUTES = {}
for _ids, _route in (
        (tuple(TECHNIQUE_CAMERA_PRESET),
         "director:ai_camera_preset"),
        (tuple(TECHNIQUE_TRANSITION), "director:ai_transition"),
        (tuple(TECHNIQUE_LUT), "director:ai_lut"),
        (("viewpoint_switch", "cam_orbit_sweep",
          "cam_whip_pan"), "director:ai_viewpoint_sequence"),
        (("capture_passes",), "director:ai_capture_passes"),
        (("cam_decisive_hold",),
         "director:ai_decisive_hold+render:hold"),
        (("height_rising", "height_falling"),
         "director:ai_height_transition"),
        (("speed_ramp_fast", "speed_up", "spd_ramp_up"),
         "director:ai_speed_fast+speed_ramp"),
        (("speed_ramp_slow", "slow_motion", "spd_slow_kill",
          "spd_ramp_down"), "director:speed_ramp_slow"),
        (("hit_stop", "spd_hit_stop"),
         "director:speed_ramp_hit_stop"),
        (("beat_pulse", "beat_pulse_fx"),
         "director:ai_beat_effect"),
        (("skillshot_emphasis", "skill_glow"),
         "director:ai_skillshot_emphasis"),
        (("shake", "shake_fx"), "director:ai_shake"),
        (("punch_in", "cam_dolly_zoom"),
         "director:ai_punch"),
        (("saturation_boost",), "director:ai_saturation"),
        (("contrast_boost",), "director:ai_contrast"),
        (("cinema_bars",), "director:ai_cinema_bar_fraction"),
        (("motion_blur_fx",), "director:ai_motion_blur"),
        (("tr_cut",), "director:ai_transition_seconds"),
        (tuple(TECHNIQUE_ZOOM_TYPE),
         "director:ai_zoom_type+render:zoom_envelope"),
        (("sfx_ducking", "aud_impact_duck"),
         "director:output_plan.sfx_ducking"),
        (("fade_in_out", "aud_fade_out_finale"),
         "director:output_plan.fades"),
        (("bgm_balance",), "director:output_plan.volumes"),
        (("aud_beat_pulse",), "director:output_plan.beat_pulse"),
):
    for _tid in _ids:
        _TECHNIQUE_FIELD_ROUTES.setdefault(_tid, _route)
for _tid, _route in _TECHNIQUE_FIELD_ROUTES.items():
    TECHNIQUE_EXECUTION.setdefault(_tid, _route)


def technique_usage_counts(prev_choices):
    """fix130: id -> times used in already-chosen shots."""
    counts = {}
    for row in prev_choices or []:
        for tid in set(_row_techniques(row)):
            if tid in TECHNIQUE_SYSTEMS:
                counts[tid] = counts.get(tid, 0) + 1
    return counts


# Unused ids the prompt pushes first: fix127 + fix130 ids sat
# unused while sweep/teal_orange repeated (montage_26).
_UNUSED_PRIORITY = FIX127_TECHNIQUES + FIX130_TECHNIQUES


def technique_usage_table(prev_choices, banned=None):
    """fix130 usage-count table shown at the TOP of the
    per-shot prompt from attempt 0 (prev_choices = shots
    already chosen; empty on shot 1).  >=3 uses = banned for
    this shot; unused ids are the priority candidates.  The
    AI still chooses; this is measurement, not assignment."""
    prev = [r for r in (prev_choices or [])
            if isinstance(r, dict)]
    counts = technique_usage_counts(prev)
    used = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    banned = [tid for tid, c in used if c >= 3]
    _banned = set(banned or ())
    _banned |= PRESENTATION_EXCLUDED_TECHNIQUES
    unused = [t for t in _UNUSED_PRIORITY
              if t not in counts and t not in _banned]
    unused += [t for t in VALID_TECHNIQUES
               if t not in counts and t not in unused
               and t not in _banned]
    eff_counts = {}
    dec_counts = {}
    for row in prev:
        for eff in _row_effective_kill_effects(row):
            eff_counts[eff] = eff_counts.get(eff, 0) + 1
        dec = _row_declared_kill_effect(row)
        if dec:
            dec_counts[dec] = dec_counts.get(dec, 0) + 1
    fmt = lambda items: (", ".join(
        f"{k}x{v}" for k, v in items) or "なし")
    lines = [
        "# 使用回数表（実測、必ず見て選ぶ）",
        # fix146 budget: full count table crowded the prompt;
        # featured lines carry per-id counts, here only >=2.
        f"- technique使用回数(2回以上): "
        f"{fmt([(k, v) for k, v in used if v >= 2])}",
        "- 3回以上で使用禁止: "
        + (", ".join(banned) if banned else "なし"),
        "- 未使用優先id: "
        + ", ".join(unused[:8])
        + (f"（他未使用{len(unused) - 8}件はカタログ先頭）"
           if len(unused) > 8 else ""),
        "- 有効kill_effect使用回数: "
        f"{fmt(sorted(eff_counts.items()))}"
        f" / 宣言kill_effect: {fmt(sorted(dec_counts.items()))}",
    ]
    return "\n".join(lines)


# fix228 (Aimin): split the catalog by technique family
# with headed sections so the AI does not have to read
# everything every shot.  No compression, no batching,
# per-shot judgment unchanged (11 shots = 11 looks).
# Scene-relevant families come first with detail; the
# rest are ID-only lists.  Every id stays selectable --
# ID-only is presentation, never a narrowed choice set.
_CATALOG_SYSTEM_ORDER = (
    "camera", "lens", "temporal", "color", "light",
    "spatial", "transition", "audio", "masking",
    "character_follow", "skill_emphasis")
_CATALOG_SYSTEM_LABELS = {
    "camera": "カメラ", "lens": "レンズ",
    "temporal": "速度・時間", "color": "色",
    "light": "光", "spatial": "空間・揺れ",
    "transition": "遷移", "audio": "音量",
    "masking": "マスク",
    "character_follow": "キャラ追従",
    "skill_emphasis": "スキル強調",
}
# Scene type -> families shown in detail.  Single source
# for the featured core systems below (_FEATURED_BY_SECTION
# aliases this) so presentation and selection cannot drift.
_CATALOG_DETAIL_BY_SECTION = {
    "intro": ("camera", "color", "audio", "lens"),
    "outro": ("camera", "color", "transition", "audio"),
    "build": ("camera", "transition", "light", "temporal"),
    "climax": ("spatial", "temporal", "color",
               "skill_emphasis"),
    "drop": ("spatial", "light", "temporal", "camera"),
    "high": ("camera", "spatial", "skill_emphasis",
             "color"),
    "quiet": ("camera", "color", "lens", "audio"),
    "afterglow": ("camera", "color", "transition",
                  "audio"),
    "mid": ("camera", "color", "temporal",
            "character_follow"),
}


def catalog_detail_systems(section_key="mid",
                           skillshot=False,
                           multi_kill=1):
    """fix228: families detailed for this scene.

    Base set from the music section; scene material adds
    skill families for skillshot kills and spatial/camera
    for multi-kills.  Material only -- the AI still picks
    from every family, ID-only ones included."""
    systems = list(_CATALOG_DETAIL_BY_SECTION.get(
        section_key, _CATALOG_DETAIL_BY_SECTION["mid"]))
    extra = []
    if skillshot:
        extra += ["character_follow", "skill_emphasis"]
    try:
        multi = int(multi_kill or 1)
    except (TypeError, ValueError):
        multi = 1
    if multi >= 2:
        extra += ["spatial", "camera"]
    for sys_name in extra:
        if sys_name not in systems:
            systems.append(sys_name)
    return tuple(systems)


def _catalog_section_heading(sys_name, detail):
    return (f"[{sys_name}]"
            f"{_CATALOG_SYSTEM_LABELS[sys_name]}・"
            f"{'詳細' if detail else 'IDのみ'}:")


def _catalog_section_order(detail_systems):
    """Detail families first (scene order), then the rest
    in fixed family order.  None = every family detailed
    in fixed order (global/master whole-plan catalog)."""
    if detail_systems is None:
        return [(s, True) for s in _CATALOG_SYSTEM_ORDER]
    detail = tuple(detail_systems)
    return ([(s, True) for s in detail]
            + [(s, False) for s in _CATALOG_SYSTEM_ORDER
               if s not in detail])


def _compact_technique_catalog(prev_choices=None, banned=None, short=False,
                               section_key=None, skillshot=False,
                               multi_kill=1):
    """fix130 catalog WITH 1-line descriptions, split by
    family (fix228).

    Ids inside each system are ordered unused-first (by the
    usage counts of already-chosen shots), so the tail-of-
    list ids the AI never reached in montage_26 now lead.
    Every id shown executes (TECHNIQUE_EXECUTION).
    section_key=None (global/master): every family detailed.
    With a scene section_key, scene-relevant families are
    detailed first and the rest drop to ID-only lists;
    every id remains selectable either way."""
    counts = technique_usage_counts(prev_choices)
    order = {tid: i for i, tid in enumerate(VALID_TECHNIQUES)}
    groups = {}
    _banned = set(banned or ()) | PRESENTATION_EXCLUDED_TECHNIQUES
    for tid in VALID_TECHNIQUES:
        if tid in _banned:
            continue
        groups.setdefault(TECHNIQUE_SYSTEMS[tid], []).append(tid)
    if short:
        # fix136 budget header (full guidance in global)
        lines = ["# 技術カタログ（実行可能idのみ、2-6個選ぶ。"
                 "kill_effect変換id最大2、衝突ペア禁止、"
                 "cam_hold_still=何もしないも正当）"]
    else:
        lines = [
        "# 実行可能な技術カタログ(Premiere Pro/After Effects/"
        "DaVinci Resolve/FCP/Blender/lolnam/映画/MV技法の実行可能"
        "なものだけ。全部あなたが選ぶ。プログラムは勝手に付けない)",
        "# 3段階で選ぶ: (1)系統を2-3個 (2)場面に合う候補 "
        "(3)techniquesにidを2-6個。同じ系統ばかり・lightばかりは"
        "単調で禁止に近い。cam_orbit_sweepは全体の3割まで。"
        "kill_effectに変換されるidは最大2個まで（3個以上は"
        "訂正再質問）。camera/transition/LUT系は先頭のidが"
        "preset/transition_in/lutを決める",
        "[場面別] intro/outro=camera+color+audio"
        "(wide_establish,fx_depth_blur,col_cool_blue,"
        "aud_crossfade_cut) build=camera+transition+light"
        "(push_in,tr_dissolve,fx_skill_anticipation_zoom) "
        "drop/climax=spatial+temporal+color"
        "(shake_bass_pulse,fx_shockwave,spd_slow_kill,"
        "fx_radial_blur) skillshot=character_follow+"
        "skill_emphasis(fx_skill_aura,fx_skill_outline,"
        "fx_speed_lines,fx_ground_ripple,"
        "fx_target_lock_reticle) "
        "finale=camera+color+transition(high_crane,"
        "fx_particle_burst,fx_anamorphic_streak,fade_black) "
        "multi_kill=camera+spatial(cam_orbit_sweep,"
        "shake_rotate_snap,fx_shockwave)",
        "[系統別] 関係あり系統は詳細を先に、他系統は"
        "IDのみで後に置く。IDのみも選択可（絞り込みでない）",
        "[スキル系] skillshot=0のショットでもスキル系"
        "technique(fx_skill_*/aud_skill_*等)は選んでよい"
        "（発動近似時刻で実行される）。skillshot_emphasisの"
        "低さで禁止されない",
        "[masking] fx_mosaic_characterは選択禁止（不要判定）。"
        "aud_skill_duckとaud_skill_accentは"
        "同じショットに両方入れない",
        "[キル時カメラ] cam_hold_still（何もしないも正当な"
        "演出判断）を先頭に、シェイク必須ではない。"
        "camera_kill_momentでprimary(必須・hold可・シェイク"
        "5種も可)/secondary(任意0-1)/intensity/timingを"
        "場面で判断する。section別優先: intro/outro="
        "cam_hold_still/cam_pull_back_slow/cam_fov_wide、"
        "build=cam_orbit_reverse/cam_orbit_accel/"
        "cam_follow_lag、climax/finale=cam_push_in_fast/"
        "cam_crane_up/shake系、既に寄ってる=cam_hold_still、"
        "広い=cam_push_in_slow/cam_fov_narrow。"
        "クランプ: push-in速度+20-35%/s上限、orbit<=2.1°/s、"
        "pitch25-65°",
        ]
    detail_systems = (
        None if section_key is None else
        catalog_detail_systems(section_key, skillshot,
                               multi_kill))
    for sys_name, detail in _catalog_section_order(
            detail_systems):
        ids = sorted(groups.get(sys_name, []),
                     key=lambda t: (counts.get(t, 0), order[t]))
        if not ids:
            continue
        heading = _catalog_section_heading(sys_name, detail)
        if not detail:
            # fix228: ID-only family list; still selectable.
            lines.append(heading + ",".join(ids))
        elif short:
            # fix136 budget: id + <=10-char gloss; the
            # full 1-line descriptions stay in the global
            # catalog.  fix127 lesson (id-only = unused)
            # is kept by retaining a gloss per id.
            lines.append(
                heading + "; ".join(
                    f"{t}({TECHNIQUE_DESCRIPTIONS[t][:3]})"
                    for t in ids))
        else:
            lines.append(
                heading + "; ".join(
                    f"{t}({TECHNIQUE_DESCRIPTIONS[t]})"
                    for t in ids))
    lines += [
        "[整合] 山場=close+低pitch+kill_effect強+emphasis高+"
        "deepスロー。静か=far+high+effect控えめ。明るくなる系"
        "(flash/bloom/light_streak)ばかり・全部盛り・全部同じは"
        "単調。techniquesと詳細フィールドを整合させること。"
        "有効kill_effectはtechniques先頭側の変換idで決まる"
        "ので、宣言kill_effectと食い違わせないこと",
        "[衝突ペア禁止] " + ", ".join(
            f"{a}+{b}" for a, b in TECHNIQUE_CONFLICTS if a not in _banned and b not in _banned),
        "[実行不可・選択肢に無い] フィルムグレイン,ブロックノイズ,"
        "キル文字,ダサいSFX,レンズフレア,スピン遷移,EQ/リバーブ",
    ]
    return "\n".join(lines)



# fix138 featured catalog (Aimin: many choices are good;
# DeepSeek: 164 ids with descriptions overflow the 4B
# prompt budget, so only 7 safe ids were ever chosen --
# montage_27).  All 164 stay selectable: 35 featured ids
# carry descriptions + usage counts, the remaining ~129
# are ID-only by category.  Featured rotates per shot so
# different ids get described across the montage.
# fix228: single source with the catalog split above.
_FEATURED_BY_SECTION = _CATALOG_DETAIL_BY_SECTION
_SYSTEM_ENERGY = {
    "spatial": 0.9, "light": 0.85, "skill_emphasis": 0.8,
    "temporal": 0.7, "masking": 0.6, "lens": 0.55,
    "character_follow": 0.5, "camera": 0.45,
    "transition": 0.4, "color": 0.35, "audio": 0.3,
}
_FEATURED_LAST = {}


def featured_techniques(prev_choices=None, banned=None,
                        section_key="mid", index=0,
                        energy=0.5):
    """35 featured ids: Core12 (section systems, usage<2)
    + Unused10 (usage0, energy-close) + Variety8 (rotation
    by shot index) + Wildcard5 (seeded random).  Neg-banned
    ids never featured; every other id remains selectable
    from the ID-only remainder."""
    import random as _random
    counts = technique_usage_counts(prev_choices)
    banned = set(banned or ()) | PRESENTATION_EXCLUDED_TECHNIQUES
    avail = [t for t in VALID_TECHNIQUES if t not in banned]
    order = {t: i for i, t in enumerate(VALID_TECHNIQUES)}
    picked, layers = [], {}

    def _take(cands, want, layer):
        got = []
        for t in cands:
            if len(got) >= want:
                break
            if t not in picked:
                picked.append(t)
                layers[t] = layer
                got.append(t)
        return got

    systems = _FEATURED_BY_SECTION.get(
        section_key, _FEATURED_BY_SECTION["mid"])
    core = sorted(
        (t for t in avail if counts.get(t, 0) < 2),
        key=lambda t: (
            systems.index(TECHNIQUE_SYSTEMS[t])
            if TECHNIQUE_SYSTEMS[t] in systems else 9,
            counts.get(t, 0), order[t]))
    _take(core, 12, "core")
    unused = sorted(
        (t for t in avail if counts.get(t, 0) == 0),
        key=lambda t: (
            abs(_SYSTEM_ENERGY.get(
                TECHNIQUE_SYSTEMS[t], 0.5)
                - _finite(energy, 0.5)), order[t]))
    _take(unused, 10, "unused")
    rest = [t for t in avail if t not in picked]
    if rest:
        start = (int(index) * 8) % len(rest)
        _take(rest[start:] + rest[:start], 8, "variety")
    rest = [t for t in avail if t not in picked]
    _random.Random(7919 * (int(index) + 1)
                   + len(prev_choices or [])).shuffle(rest)
    _take(rest, 5, "wildcard")
    if len(picked) < 35:  # heavy neg profile: fill by usage
        _take(sorted(avail, key=lambda t: (
            counts.get(t, 0), order[t])),
            35 - len(picked), "fill")
    return picked[:35], layers


def featured_catalog_text(prev_choices=None, banned=None,
                          section_key="mid", index=0,
                          energy=0.5, progress=None,
                          skillshot=False, multi_kill=1):
    """fix228 split catalog for one shot.

    Families are headed sections, scene-relevant families
    first (featured ids marked * with usage counts), other
    families ID-only after.  Every non-banned id stays
    selectable, ID-only included.  Descriptions live in
    the global catalog (_compact_technique_catalog with a
    scene section_key shows them for relevant families);
    repeating them per shot measured +323..574 est.
    tokens/shot, against the split's speed purpose.
    Per-shot judgment count is unchanged."""
    counts = technique_usage_counts(prev_choices)
    featured, layers = featured_techniques(
        prev_choices, banned, section_key, index, energy)
    _FEATURED_LAST[int(index)] = list(featured)
    banned = set(banned or ()) | PRESENTATION_EXCLUDED_TECHNIQUES
    # fix140 camera monotony: present featured sorted by
    # usage ascending so unused ids are read first.
    featured = sorted(featured, key=lambda t: counts.get(t, 0))
    _feat_set = set(featured)
    detail_systems = catalog_detail_systems(
        section_key, skillshot, multi_kill)
    selectable = [t for t in VALID_TECHNIQUES
                  if t not in banned]
    lines = [
        f"# 技術カタログ系統別（全{len(selectable)}件可、"
        "*featured35優先。関係あり系統を先に、"
        "IDのみ系統も選択可。2-6個、kill_effect変換id"
        "最大2、衝突ペア禁止）",
    ]
    rest = [t for t in selectable if t not in _feat_set]
    for sys_name, detail in _catalog_section_order(
            detail_systems):
        feat = [t for t in featured
                if TECHNIQUE_SYSTEMS[t] == sys_name]
        others = [t for t in selectable
                  if TECHNIQUE_SYSTEMS[t] == sys_name
                  and t not in _feat_set]
        if not feat and not others:
            continue
        parts = []
        for t in feat:
            part = "*" + t
            if detail and counts.get(t):
                part += f"(使用x{counts[t]})"
            parts.append(part)
        parts += others
        heading = (
            f"[{sys_name}]"
            f"{_CATALOG_SYSTEM_LABELS[sys_name]}・"
            f"{'関係あり' if detail else 'IDのみ'}:")
        lines.append(heading + ",".join(parts))
    lines.append(
        "[衝突ペア禁止] " + ", ".join(
            f"{a}+{b}" for a, b in TECHNIQUE_CONFLICTS
            if a not in banned and b not in banned
            and (a in _feat_set or b in _feat_set)))
    (progress or print)(
        f"  [CATALOG_SELECT] shot={int(index) + 1} "
        f"section={section_key} featured={len(featured)} "
        f"core={[t for t in featured if layers.get(t) == 'core'][:4]}"
        f"... rest_id_only={len(rest)} "
        f"detail={','.join(detail_systems)}")
    return "\n".join(lines)


def catalog_diversity_metrics(rows):
    """fix138 targets: unique>=20, outside_featured>=1."""
    used = []
    outside = 0
    for i, row in enumerate(rows or []):
        feat = set(_FEATURED_LAST.get(i) or [])
        for t in _row_techniques(row):
            used.append(t)
            if feat and t not in feat:
                outside += 1
    return {"unique_techniques": len(set(used)),
            "outside_featured": outside,
            "target_unique": 20,
            "target_outside_featured": 1}


def _full_technique_catalog():
    return _compact_technique_catalog() + "\n" + "\n".join([
        "[kill_effect] flash,ca_pulse,bloom_burst,zoom_punch,"
        "lens_barrel,lens_pincushion,edge_pop,monochrome_flash,"
        "color_invert,light_streak,afterimage,radial_blur,"
        "perspective_tilt,rotate_tilt,none。明るくなる系"
        "(flash/bloom/light_streak)ばかりにしない。系統を散らす",
        "[スキル強調] skillshot_emphasis 0-1,skillshot_color "
        "gold/violet/cyan/orange/red,skillshot_timing "
        "pre_kill/kill/post_kill",
        "[使い分け] 山場=close+low or high+kill_effect強+"
        "emphasis高+deepスロー。静か=far+high+effect控えめ。"
        "全部盛り・全部同じは単調。techniquesと詳細フィールド"
        "（kill_effect等）を整合させること",
    ])



TECHNIQUE_CATALOG = _full_technique_catalog()
TECHNIQUE_CATALOG_COMPACT = _compact_technique_catalog()

_STYLE_TO_PRESET = {
    "orbit": "orbit_right",
    "push_in": "push_in",
    "pull_out": "pull_back",
    "crane": "high_crane",
}

JANETTO_STYLE_DOC = """\
# 参考スタイル: じゃねっとさん実測（836投稿列挙・830本目視・直近18本モーション測定）
# + lolnam撮影方式。ローカルAIはこの基準で判断すること。
- 核: 派手なエフェクト盛りではなく、引いたワイドで位置関係を読ませ、
  スキル/キルの山場だけ緩やかに寄るか色を転ばせ、すぐ引いて結果を見せる。
- 占有率（画面高比）: ワイド4〜8%（全体の5〜7割）/ 追走ミディアム8〜15% /
  スキル・キル寄り15〜25%（通常ピーク10〜22%）/ ヒーロー25〜50%は原則1本1回。
  占有率だけ真似て寄り過ぎない。主人公だけのアップ禁止、2人と戦闘が読める画。
- 俯角: ワイド50〜65° / ミディアム40〜55° / 寄り25〜40°。寄る=俯角を下げる、
  引く=上げる。基準は56°前後、山場で20°級まで。FOV40固定（lolnam）、
  寄り引きはズームでなくカメラ位置移動。
- カット: 1戦闘ワンカット志向。カットは場所・局面が変わる時だけ
  （16〜55秒でハードカット0〜2回）。画角変化はカメラ移動で作る。
  音ハメのカット/キルはビート・ダウンビートに置くが、戦闘を細切れにしない。
- 動き: 常時緩く動く。回り込み中央値2.1°/秒、通常上限2.5°/秒・一方向、
  逆回転なし。山場の寄りは+20〜35%/秒を1〜2.5秒（8%→18%を2秒級）。
  引きは-20〜-47%/秒。寄った後は引いて結果を見せる。寄りっぱなし禁止。
- 山場: 寄りゼロ+放射ブラー/発光1発も主流。強調順は 寄り > スキルVFX発光 >
  周辺ブラー(DoF/霧) > 白フラッシュ。全面色転びは1ショット1支配色相。
- 色: 茶褐色の地面を低彩度に沈め、川/空のティールとスキル光
  （紫/ピンク/水色/金/橙）だけ高彩度に残す。Warm(Fog)系。
  黒を持ち上げ、白霧で奥行き。紫一色に染めるのは色転びの山場だけ。
- 終わり: 決め画保持2〜4秒 / 引きの余韻 / 霧・ブラーフェード0.5〜1.5秒。
  ブツ切りしない。フィナーレはスロー+俯瞰+暖色。
- 表示: HUDなし、HPバーのみが現在形。キル文字なし。
- スピードランプ: 移動1.20〜1.35x → キル0.55〜0.65x → 余韻1.0x
  （0.50未満の極端なスローは使わない）
- 構成の型（実測）: 俯瞰導入→スキル/R発動で急接近→
  ローアングル+スロー→俯瞰復帰→ドロップで急ズーム→
  シェイク/回転ブラー近接→終盤ズーム引き+フラッシュ。
  viewpoint_sequenceとbeat_effectでこの流れを組む。
  音ハメはイベント×ビート、山場だけ強く、連打しない
  （クールダウン）。弱拍は弱く、強拍/ドロップは派手に。
- 開始の型: 俯瞰遠距離ワンカット→緩やかに寄る→スキル発動で
  急push-in+ブラー→強拍カットでローアングル近接+強いスロー→
  着弾で俯瞰へ急復帰+フラッシュ。camera_mode=preset（viewpoint_sequenceで視点切替）
  のcamera_segments（beat_start/beat_end/preset/easing）で
  拍範囲ごとに視点を切り替える。数値は固定せず実音楽の
  ダウンビートに合わせAIが決める。
- 却下済み: キル文字/SKILLSHOT文字、フィルムグレイン、between()点滅、
  定数CA、過剰なshake、mpdecimate、チーズSFX、スマートカット、暗いビネット
"""


def _cache_dir():
    try:
        base = Path.home()
    except (RuntimeError, OSError):
        # Path.home() raises when HOME/USERPROFILE cannot be
        # determined (service account, stripped environment);
        # fall back to the temp folder instead of failing AI.
        base = Path(tempfile.gettempdir())
    p = base / ".cache" / "montage_studio" / "ai_director"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as _exc:
        # cache is best-effort; reads/writes handle failure,
        # but a broken cache dir means a full AI re-ask
        _except_log("ai_cache_dir_mkdir", _exc, once=True)
    return p


CACHE_VERSION = 17  # fix122: new-id minimum removed (Aimin 2026-12-20)
# fix130: effective-effect scoring + novelty + new catalog;
# old cached plans must re-ask (policy + fingerprint in key,
# CACHE_VERSION itself stays 17; see test_fix122).
# fix153: deadline/gate caps + colour-base prompt;
# cached plans must re-ask.
DIVERSITY_SELECTION_POLICY = "fix210-p0-no-completion-v1"
# fix127: catalog fingerprint in the cache key, so adding
# techniques re-asks the AI instead of replaying a cached
# plan that could never have chosen the new ids.
# fix210: prompt material hash in the cache key, so any
# prompt wording change re-asks instead of replaying a plan
# directed under old material (was stuck at fix153 policy).
_PROMPT_MATERIAL_HASH = hashlib.sha256(
    (JANETTO_TIER1 + "|" + UNIT_SHOT_GUIDANCE + "|"
     + BASE_GRADE_CANDIDATES_TEXT
     # fix239: fix238 per-shot material was not in this
     # hash, so a cached plan directed under old material
     # was replayed instead of re-judged (montage_60).
     + "|fix238-material-v1"
     + "|fix239-group-scene-reconcile-v1").encode(
        "utf-8")).hexdigest()[:12]
_TECHNIQUE_CATALOG_FINGERPRINT = hashlib.sha256(
    (",".join(VALID_TECHNIQUES) + "|"
     + "|".join(f"{k}:{v}" for k, v in
                TECHNIQUE_DESCRIPTIONS.items())
     + "|" + DIVERSITY_SELECTION_POLICY
     + "|fix228-split-v1|fix229-camera-jump-v1"
     + "|" + _PROMPT_MATERIAL_HASH).encode(
        "utf-8")).hexdigest()[:12]


def _cache_key(shot_plan):
    if isinstance(shot_plan, dict):
        # Exclude our own previous result: including it made
        # every re-run miss the cache it had just written.
        shot_plan = {k: v for k, v in shot_plan.items()
                     if k != "ai_director"}
    try:
        payload = json.dumps(
            {"cache_version": CACHE_VERSION, "model": AI_MODEL,
             "catalog": _TECHNIQUE_CATALOG_FINGERPRINT,
             "diversity_selection": DIVERSITY_SELECTION_POLICY,
             "prompt_hash": _PROMPT_MATERIAL_HASH,
             "plan": shot_plan},
            sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as _exc:
        # Circular refs / exotic keys: cache simply misses.
        _except_log("ai_cache_key_payload", _exc, once=True)
        payload = repr((CACHE_VERSION, AI_MODEL,
                        DIVERSITY_SELECTION_POLICY,
                        type(shot_plan)))
    return hashlib.sha256(
        payload.encode("utf-8", "replace")).hexdigest()[:16]


VALID_TARGET_FOCUS_FALLBACKS = ("killer_only", "victim_only", "raise")


def _valid_target_focus_fallback(fb):
    """Single value or AI-ordered priority list (fix117).

    A list lets the AI rank e.g. ["killer_only", "victim_only",
    "raise"] so a one-sided trajectory follows the AI's own order
    instead of stopping on a mismatch; the program only executes
    the order.  Single strings stay valid (backward compatible)."""
    if isinstance(fb, str):
        return fb in VALID_TARGET_FOCUS_FALLBACKS
    return (isinstance(fb, list) and len(fb) > 0
            and all(v in VALID_TARGET_FOCUS_FALLBACKS for v in fb)
            and len(set(fb)) == len(fb))


def _valid_preset_names():
    try:
        from .camera_presets import CAMERA_PRESETS
        return set(CAMERA_PRESETS.keys())
    except Exception as _exc:
        _except_log("valid_preset_names_import", _exc,
                    once=True)
        return set()


def fix218_field_problems(row):
    """fix218 named problems for transition-mask / zoom /
    merihari AI fields.  Missing, invalid, out-of-range
    or mutually inconsistent values are named for the
    correction re-question; nothing is defaulted,
    clamped or merged by the program."""
    row = row if isinstance(row, dict) else {}
    probs = []
    for field, valid in (
            ("transition_mask", VALID_TRANSITION_MASKS),
            ("zoom_type", VALID_ZOOM_TYPES),
            ("zoom_endpoint_timing",
             VALID_ZOOM_ENDPOINT_TIMINGS),
            ("merihari_profile", VALID_MERIHARI_PROFILES)):
        if row.get(field) not in valid:
            probs.append(f"{field}:{row.get(field)}")
    for field, (lo, hi) in FIX218_NUM_RANGES.items():
        v = row.get(field)
        if not _is_number(v):
            probs.append(field)
        elif not (lo <= float(v) <= hi):
            probs.append(f"{field}:{v} not in [{lo},{hi}]")
    def _num(field):
        v = row.get(field)
        return float(v) if _is_number(v) else None
    mask = row.get("transition_mask")
    if mask in VALID_TRANSITION_MASKS and mask != "none":
        sec, st = (_num("transition_mask_seconds"),
                   _num("transition_mask_strength"))
        if sec is not None and sec < 0.05:
            probs.append(
                "transition_mask_seconds<0.05 with mask")
        if st is not None and st < 0.05:
            probs.append(
                "transition_mask_strength<0.05 with mask")
    timing, off = (row.get("zoom_endpoint_timing"),
                   _num("zoom_endpoint_offset_s"))
    if timing in VALID_ZOOM_ENDPOINT_TIMINGS \
            and off is not None:
        lo, hi = {"approach_end": (-1.5, 0.0),
                  "kill": (-0.15, 0.15),
                  "post_kill": (0.0, 1.5),
                  "beat": (-1.5, 1.5)}[timing]
        if not (lo <= off <= hi):
            probs.append(
                f"zoom_endpoint_offset_s:{off} "
                f"inconsistent with {timing} [{lo},{hi}]")
    ztype, push = row.get("zoom_type"), _num(
        "merihari_push_seconds")
    if push is not None:
        if ztype == "snap_cut" and push > 0.40:
            probs.append(
                "merihari_push_seconds>0.40 with snap_cut")
        if ztype == "slow_push" and push < 0.80:
            probs.append(
                "merihari_push_seconds<0.80 with slow_push")
    profile = row.get("merihari_profile")
    hold_b = _num("merihari_hold_before_s")
    pull = _num("merihari_pull_seconds")
    if hold_b is not None:
        if profile in ("static_push_hold",
                       "static_push_pull") and hold_b < 0.15:
            probs.append(
                "merihari_hold_before_s<0.15 with "
                f"{profile}")
        if profile == "continuous_push" and hold_b > 0.20:
            probs.append(
                "merihari_hold_before_s>0.20 with "
                "continuous_push")
    if pull is not None and profile in (
            "static_push_pull", "push_hold_pull") \
            and pull <= 0:
        probs.append(
            f"merihari_pull_seconds=0 with {profile}")
    tech = row.get("techniques")
    if isinstance(tech, list):
        zoom_ids = [t for t in tech
                    if t in TECHNIQUE_ZOOM_TYPE]
        if len(zoom_ids) > 1:
            probs.append(
                "zoom_techniques_too_many:"
                + "+".join(zoom_ids))
        elif zoom_ids and ztype in VALID_ZOOM_TYPES \
                and TECHNIQUE_ZOOM_TYPE[zoom_ids[0]] != ztype:
            probs.append(
                f"zoom_technique_conflict:{zoom_ids[0]}"
                f"!=zoom_type:{ztype}")
    return probs


def missing_required_ai_fields(
        result, n_shots=None,
        allow_derived_camera_kill_moment=False,
        neg_profile=None):
    """fix109: AI-required per-shot fields gate.

    Returns a list of "shot-i:field" strings for every required
    AI decision that is absent/invalid.  Empty list = usable.
    The program never fills these with defaults: a cached plan
    from an older prompt schema, or a fresh AI answer that drops
    a field, must be re-asked, not silently completed.
    """
    missing = []
    if neg_profile is None and isinstance(result, dict):
        neg_profile = result.get("neg_profile")
    shots = result.get("shots") if isinstance(result, dict) else None
    if not isinstance(shots, list) or not shots:
        return ["shots"]
    if n_shots is not None and len(shots) < n_shots:
        missing.append(f"shots[{len(shots)}<{n_shots}]")
    valid_presets = _valid_preset_names()
    # fix110: every creative decision is the AI's.  A field the AI
    # did not return must trigger a correction retry / abort, never
    # a program-side default (shake/bloom/flash/saturation/...).
    _enum_required = {
        "tier": VALID_TIERS, "lut": VALID_LUTS,
        "camera_track_target": VALID_TRACK_TARGETS,
        "transition_in": VALID_TRANSITIONS,
        "skillshot_color": VALID_SS_COLORS,
        "skillshot_timing": VALID_SS_TIMINGS,
        "kill_effect": VALID_KILL_EFFECTS,
        "beat_effect": VALID_BEAT_EFFECTS,
        "camera_mode": VALID_CAMERA_MODES,
        "motion_blur": VALID_MOTION_BLUR,
        "distance_band": VALID_DISTANCE_BANDS,
        "pitch_band": VALID_PITCH_BANDS,
        "height_transition": VALID_HEIGHT_TRANSITIONS,
    }
    _num_required = (
        "camera_distance_mult", "camera_yaw_offset_deg",
        "camera_base_yaw_deg", "camera_pitch_deg", "punch_strength", "speed_ramp_slow",
        "speed_ramp_fast", "skillshot_emphasis", "saturation",
        "contrast", "bloom_opacity", "shake", "flash_brightness",
        "cinema_bar_fraction",
        # fix215: effect-only enhancement window/strength are
        # AI decisions; missing = named re-ask, never defaults.
        "effect_enhance_strength",
        "effect_enhance_window_before",
        "effect_enhance_window_after")
    _presets_seq = []
    _colors_seq = []
    for i, ai in enumerate(shots):
        if not isinstance(ai, dict):
            missing.append(f"shot-{i + 1:03d}:not_dict")
            continue
        tf = ai.get("target_focus")
        if not (isinstance(tf, dict)
                and _is_number(tf.get("killer"))
                and _is_number(tf.get("victim"))
                and max(0.0, float(tf["killer"]))
                + max(0.0, float(tf["victim"])) > 0):
            missing.append(f"shot-{i + 1:03d}:target_focus")
        _fb235 = ai.get("target_focus_fallback")
        if isinstance(_fb235, str):
            _syn235 = {"killer": "killer_only",
                       "victim": "victim_only",
                       "killer-only": "killer_only",
                       "victim-only": "victim_only"}
            if _fb235.strip().lower() in _syn235:
                ai["target_focus_fallback"] = \
                    _syn235[_fb235.strip().lower()]
                ai["target_focus_fallback_normalised"] = True
        if not _valid_target_focus_fallback(
                ai.get("target_focus_fallback")):
            missing.append(
                f"shot-{i + 1:03d}:target_focus_fallback")
        preset = ai.get("camera_preset")
        if valid_presets and preset not in valid_presets:
            # camera_style is an older AI vocabulary that maps to a
            # preset; accept it only when the AI actually chose it.
            if ai.get("camera_style") not in VALID_CAMERA_STYLES:
                missing.append(f"shot-{i + 1:03d}:camera_preset")
                preset = None
        _presets_seq.append(preset)
        _colors_seq.append(ai.get("skillshot_color"))
        # fix111: viewpoint_sequence = AI-chosen 1-3 presets shown
        # in order inside one shot (multi-viewpoint, Aimin request).
        if ai.get("camera_mode") == "preset_sequence":
            _seg = ai.get("camera_segments")
            _ok = isinstance(_seg, list) and 1 <= len(_seg) <= 4
            if _ok:
                _prev_end = None
                for _s in _seg:
                    if not (isinstance(_s, dict)
                            and _is_number(_s.get("beat_start"))
                            and _is_number(_s.get("beat_end"))
                            and _s["beat_end"] > _s["beat_start"]
                            and _s.get("preset") in
                            (valid_presets or {_s.get("preset")})
                            and _s.get("easing") in VALID_EASINGS
                            and (_prev_end is None
                                 or _s["beat_start"] >= _prev_end)):
                        _ok = False
                        break
                    _prev_end = _s["beat_end"]
            if not _ok:
                missing.append(
                    f"shot-{i + 1:03d}:camera_segments")
        if ai.get("camera_mode") == "free":
            _kf = ai.get("camera_keyframes")
            if not (isinstance(_kf, list) and 2 <= len(_kf) <= 8
                    and all(isinstance(k, dict)
                            and _is_number(k.get("beat_offset"))
                            and _is_number(k.get("yaw"))
                            and _is_number(k.get("pitch"))
                            and _is_number(k.get("dist"))
                            and k.get("easing") in VALID_EASINGS
                            for k in _kf)):
                missing.append(
                    f"shot-{i + 1:03d}:camera_keyframes")
        _vp = ai.get("viewpoint_sequence")
        if not (isinstance(_vp, list) and 1 <= len(_vp) <= 3
                and all(isinstance(v, str)
                        and (not valid_presets or v in valid_presets)
                        for v in _vp)):
            missing.append(f"shot-{i + 1:03d}:viewpoint_sequence")
        # fix116 measured: 4B band/numeric mismatch on most
        # shots; hard-gating killed a 13-shot plan after 2170s.
        # Numeric is the AI choice; band is only its category,
        # so re-categorise from numeric (arithmetic only).
        # Missing/invalid band still gates via enum check.
        for _bf, _nf, _ranges in (
                ("distance_band", "camera_distance_mult",
                 DISTANCE_BAND_RANGES),
                ("pitch_band", "camera_pitch_deg",
                 PITCH_BAND_RANGES)):
            if ai.get(_bf) in _ranges and _is_number(
                    ai.get(_nf)):
                _v = float(ai[_nf])
                for _name, (_lo, _hi) in _ranges.items():
                    if _lo - 0.001 <= _v <= _hi + 0.001:
                        ai[_bf] = _name
                        break
        # fix116 capture_passes: AI allocates 1-3 filming
        # patterns for this kill at its first decision.
        _passes = ai.get("capture_passes")
        if not (isinstance(_passes, list)
                and 1 <= len(_passes) <= 3
                and all(isinstance(_p, dict)
                        and (not valid_presets
                             or _p.get("preset") in valid_presets)
                        and _p.get("distance_band")
                        in VALID_DISTANCE_BANDS
                        and _p.get("pitch_band")
                        in VALID_PITCH_BANDS
                        for _p in _passes)):
            missing.append(f"shot-{i + 1:03d}:capture_passes")
        _tech = ai.get("techniques")
        if isinstance(_tech, str):
            # format tolerance only (AI choice unchanged)
            _tech = [t.strip() for t in _tech.replace(
                ";", ",").split(",") if t.strip()]
            ai["techniques"] = _tech
        if isinstance(_tech, list):
            # fix130: cap 4->6 and NO silent truncation/drop.
            # Unknown ids, >6 ids, >2 kill-effect-mapped ids
            # and cancelling pairs are named correction
            # violations fed to the retry prompt; the AI drops
            # or replaces them itself (never program-merged).
            _tech = list(dict.fromkeys(
                t for t in _tech if isinstance(t, str)))
            ai["techniques"] = _tech
            for _t in _tech:
                if _t not in VALID_TECHNIQUES:
                    missing.append(
                        f"shot-{i + 1:03d}:techniques_unknown:"
                        f"{_t}")
                elif _t in PRESENTATION_EXCLUDED_TECHNIQUES:
                    # fix146: excluded ids (impact-ring
                    # rectangle) are named corrections even
                    # if the AI recalls them from training.
                    missing.append(
                        f"shot-{i + 1:03d}:"
                        f"techniques_excluded:{_t}")
            if len(_tech) > 6:
                missing.append(
                    f"shot-{i + 1:03d}:techniques_too_many:"
                    f"{len(_tech)}>6")
            _ke_ids = [t for t in _tech
                       if t in TECHNIQUE_KILL_EFFECT]
            if len(_ke_ids) > 2:
                missing.append(
                    f"shot-{i + 1:03d}:"
                    "kill_effect_techniques_too_many:"
                    + "+".join(_ke_ids))
            for _a, _b in _technique_conflicts(_tech):
                missing.append(
                    f"shot-{i + 1:03d}:technique_conflict:"
                    f"{_a}+{_b}")
        if not (isinstance(_tech, list)
                and 2 <= len(_tech) <= 6):
            missing.append(f"shot-{i + 1:03d}:techniques")
        # fix130 shake_intensity: optional (default medium),
        # but a present invalid value is a named correction.
        if "shake_intensity" in ai and ai.get(
                "shake_intensity") not in VALID_SHAKE_INTENSITIES:
            missing.append(f"shot-{i + 1:03d}:shake_intensity")
        # fix131 neg: optional per-shot restraint declaration
        # (max 4, separate from the techniques cap of 6).
        # Unknown/over-cap and contradictions with the
        # effective (profile + shot) declaration are named
        # correction problems; program drops neither side.
        if "neg" in ai:
            _neg_ids, _neg_probs = normalize_neg_list(
                ai.get("neg"), NEG_SHOT_MAX, "neg")
            ai["neg"] = _neg_ids
            missing += [f"shot-{i + 1:03d}:{p}"
                        for p in _neg_probs]
        missing += [f"shot-{i + 1:03d}:{p}"
                    for p in neg_conflicts(ai, neg_profile)]
        # fix130 composition: occupancy target is required.
        # Absent but derivable from the AI's own distance ->
        # derived + flagged; absent and underivable, or
        # present-but-invalid -> named correction.
        _occ = ai.get("subject_occupancy_target_pct")
        if _occ is None:
            _derived_occ = derive_subject_occupancy(ai)
            if _derived_occ is None:
                missing.append(
                    f"shot-{i + 1:03d}:"
                    "subject_occupancy_target_pct")
            else:
                ai["subject_occupancy_target_pct"] = \
                    _derived_occ
                ai["subject_occupancy_derived"] = True
        elif _is_number(_occ) and 0 < float(_occ) <= 1:
            # fix234: AI answered a fraction (0.57) for a
            # percent field; normalise to percent (57)
            # and flag it.  Out-of-range after that is
            # warn-accepted and clamped at apply.
            ai["subject_occupancy_target_pct"] = round(
                float(_occ) * 100.0, 2)
            ai["subject_occupancy_fraction_converted"] = True
            if not (OCCUPANCY_RANGE[0]
                    <= ai["subject_occupancy_target_pct"]
                    <= OCCUPANCY_RANGE[1]):
                missing.append(
                    f"shot-{i + 1:03d}:"
                    "subject_occupancy_target_pct:"
                    f"{ai['subject_occupancy_target_pct']}")
        elif not _is_number(_occ) or not (
                OCCUPANCY_RANGE[0] <= float(_occ)
                <= OCCUPANCY_RANGE[1]):
            missing.append(
                f"shot-{i + 1:03d}:"
                f"subject_occupancy_target_pct:{_occ}")
        # emphasis_primary / dominant_color: AI choice,
        # derived from its own fields when absent, named
        # correction when present-but-invalid.  Stacking is
        # scored (candidate_violation_score), never a hard
        # stop here.
        _emph = ai.get("emphasis_primary")
        if _emph is None:
            # fix210: no program inference of emphasis
            missing.append(
                f"shot-{i + 1:03d}:emphasis_primary")
        elif _emph not in VALID_EMPHASIS_PRIMARY:
            missing.append(
                f"shot-{i + 1:03d}:emphasis_primary:{_emph}")
        _dom = ai.get("dominant_color")
        if _dom is None:
            if ai.get("skillshot_color") in VALID_SS_COLORS:
                ai["dominant_color"] = ai["skillshot_color"]
                ai["dominant_color_derived"] = True
        elif _dom not in VALID_DOMINANT_COLORS:
            missing.append(
                f"shot-{i + 1:03d}:dominant_color:{_dom}")
        # fix210 push-in profile: all four fields are AI
        # decisions; absent/invalid = named correction, never
        # derived defaults.  Present values are only clamped
        # to execution bounds (safety), logged as clamped.
        for _pf in ("push_in_rate_pct_per_s",
                    "push_in_duration_s"):
            if not _is_number(ai.get(_pf)):
                missing.append(f"shot-{i + 1:03d}:{_pf}")
        if ai.get("push_in_curve") not in VALID_PUSH_CURVES:
            missing.append(
                f"shot-{i + 1:03d}:push_in_curve:"
                f"{ai.get('push_in_curve')}")
        if not isinstance(ai.get("pull_back_after_push"),
                          bool):
            missing.append(
                f"shot-{i + 1:03d}:pull_back_after_push")
        if all(_is_number(ai.get(_pf)) for _pf in (
                "push_in_rate_pct_per_s",
                "push_in_duration_s")) and ai.get(
                "push_in_curve") in VALID_PUSH_CURVES and \
                isinstance(ai.get("pull_back_after_push"),
                           bool):
            _profile = clamp_push_profile(ai)
            for _pf in ("push_in_rate_pct_per_s",
                        "push_in_duration_s", "push_in_curve",
                        "pull_back_after_push"):
                ai[_pf] = _profile[_pf]
            if _profile["_clamped_fields"]:
                ai["push_profile_clamped_fields"] = \
                    _profile["_clamped_fields"]
        # fix218: transition mask / zoom / merihari are
        # required AI decisions; named re-ask, no defaults.
        missing += [f"shot-{i + 1:03d}:{p}"
                    for p in fix218_field_problems(ai)]
        # fix130 camera_kill_moment: primary (hold/shake ok)
        # + optional secondary + intensity + timing, all the
        # AI's call.  Missing/invalid = named correction;
        # old plans with an explicitly named kill-camera
        # technique derive it and carry _derived for the log.
        if not isinstance(ai.get("camera_kill_moment"), dict):
            # fix130 compat: derive only from the AI's own
            # named technique / chosen camera_preset (_derived
            # logged); prompt still requires explicit field.
            # fix210: only from a kill-camera technique the
            # AI explicitly named, never from the preset.
            _derived = derive_camera_kill_moment(
                ai, from_preset=False)
            if _derived:
                ai["camera_kill_moment"] = _derived
            else:
                missing.append(
                    f"shot-{i + 1:03d}:camera_kill_moment")
        else:
            for _prob in camera_kill_moment_problems(ai):
                missing.append(f"shot-{i + 1:03d}:{_prob}")
        # fix122: the fix121 techniques_new gate (>=1 new-prefix
        # id per shot) is removed at Aimin's direction
        # (2026-12-20: new-id minimum-1 is not mandatory).
        # Old and new catalog ids coexist freely; only the
        # 2-6 valid-id count above still gates.
        for _f, _valid in _enum_required.items():
            if ai.get(_f) not in _valid:
                missing.append(f"shot-{i + 1:03d}:{_f}")
        for _f in _num_required:
            if not _is_number(ai.get(_f)):
                missing.append(f"shot-{i + 1:03d}:{_f}")
    # fix110: camera diversity is an AI decision, but three or more
    # identical presets in a row is the measured failure shape
    # (orbit_right x4, montage_8) -> correction retry, not a
    # program-side preset substitution.
    for i in range(2, len(_presets_seq)):
        if _presets_seq[i] and _presets_seq[i] == _presets_seq[i-1] \
                == _presets_seq[i-2]:
            missing.append(
                f"shot-{i + 1:03d}:camera_preset_repeat3")
    # fix111: kill effect / colour must vary (montage_9: cyan x5).
    # fix111 measured: all-same diversity as hard gate aborted
    # production (AI repeated cyan after correction). Diversity
    # stays prompt-guided; missing/invalid fields still gate.
    return missing


# fix125: bias / energy / kill-order-reason / speed gates.
# Existing diversity_problems() keeps its fix116 contract
# (its varied-plan test rows share techniques/effect/colour);
# the stricter system gates below are a separate function that
# the per-shot retry path and the assembled-plan log both use,
# so old and new checks coexist and neither is dead code.
VALID_KILL_ROLES = ("intro", "build", "drop", "climax", "outro")
DIVERSITY_LIMITS = {
    "unique_systems_min": 4,
    "system_consecutive_max": 2,
    "light_ratio_max": 0.5,
    "cam_orbit_sweep_ratio_max": 0.3,
    "technique_id_ratio_max": 0.5,
}

# --- fix130 composition layer (janetto target analysis
# 2026-12-21: Yasuo 40.32s / 1 hard cut / one-fight one-cut,
# wide occupancy 5-10% -> climax 25-50% low angle, kill emphasis
# = push-in + pitch drop + VFX only, LTK clips 15-30s with a
# dominant colour per clip and a lingering finale; montage_26
# was 9 kills / 9 shots / a cut every ~5s).  The AI still makes
# every choice below; the program only normalises structure,
# derives a missing value from the AI's own other fields
# (_derived, same pattern as camera_kill_moment), scores
# violations for the correction hint, and clamps execution.
# Nothing here is a rule fallback that replaces AI direction:
# an absent composition field on an old cached plan derives the
# pre-existing shape (1 kill = 1 shot, climax finale) and is
# flagged _derived so the log/direction JSON shows it was not
# an AI choice; a present-but-invalid value is a named
# correction problem, never silently rewritten.
VALID_DOMINANT_COLORS = VALID_SS_COLORS + ("teal", "white",
                                           "mono")
VALID_FINALE_STYLES = ("climax", "lingering", "hero_hold",
                       "pull_back_fade")
VALID_EMPHASIS_PRIMARY = ("push_in", "color", "shake", "blur",
                          "glow", "none")
# fix233: ease_in/ease_out/smoothstep are the easing
# vocabulary the AI already uses for camera_keyframes
# (VALID_EASINGS).  montage_58 shot-006 answered
# push_in_curve=ease_in (the accelerate shape u^2) and
# was hard-rejected for vocabulary only; the bloated
# re-ask then degraded and dropped required fields.
# Every name below executes a shape in one_click.
VALID_PUSH_CURVES = ("accelerate", "ease_in", "ease_out",
                     "ease_in_out", "smoothstep", "linear")
OCCUPANCY_RANGE = (3.0, 50.0)       # % of frame height
# PUSH_RATE_RANGE/PUSH_DURATION_RANGE: constants.py.
SHOT_GROUP_MAX_KILLS = 4
SHOT_GROUP_MAX_SECONDS = 25.0
# occupancy anchors the AI is shown: wide 6 / chase 10 /
# climax 18 / hero 35 (% of frame height).
OCCUPANCY_ANCHORS = (6.0, 10.0, 18.0, 35.0)


def occupancy_from_distance_mult(mult):
    """Subject occupancy % implied by camera_distance_mult.

    occ = 6 * (1.35/mult)^3 hits the anchors the prompt shows:
    mult 1.35 -> 6% (wide), 1.14 -> 10% (chase), 0.94 -> 18%
    (climax), 0.75 -> 35% (hero).  Pure arithmetic conversion
    between two AI-chosen quantities, not a creative default."""
    if not _is_number(mult) or float(mult) <= 0:
        return None
    occ = 6.0 * (1.35 / float(mult)) ** 3
    return round(max(OCCUPANCY_RANGE[0],
                     min(OCCUPANCY_RANGE[1], occ)), 2)


def distance_mult_from_occupancy(pct):
    """Inverse of occupancy_from_distance_mult (clamped to the
    existing 0.75-1.35 execution range)."""
    if not _is_number(pct) or float(pct) <= 0:
        return None
    mult = 1.35 * (6.0 / float(pct)) ** (1.0 / 3.0)
    return round(max(DISTANCE_MULT_RANGE[0],
                     min(DISTANCE_MULT_RANGE[1], mult)), 3)


def pitch_from_occupancy(pct):
    """Pitch coupled to occupancy: 6% -> 55deg, 18% -> 30deg,
    35% -> 20deg (log-linear between anchors).  The existing
    25-65 clamp (ground-burial guard) wins over the coupling:
    35% asks for 20deg and executes at 25deg, reported via
    clamp_applied so the caller logs it instead of hiding it.
    Returns {"raw_deg", "pitch_deg", "clamp_applied"} or None."""
    if not _is_number(pct) or float(pct) <= 0:
        return None
    anchors = ((6.0, 55.0), (18.0, 30.0), (35.0, 20.0))
    x = math.log(float(pct))
    if float(pct) <= anchors[0][0]:
        (x0, y0), (x1, y1) = anchors[0], anchors[1]
    elif float(pct) >= anchors[-1][0]:
        (x0, y0), (x1, y1) = anchors[-2], anchors[-1]
    else:
        for (ax, ay), (bx, by) in zip(anchors, anchors[1:]):
            if ax <= float(pct) <= bx:
                (x0, y0), (x1, y1) = (ax, ay), (bx, by)
                break
    raw = y0 + (y1 - y0) * (x - math.log(x0)) / (
        math.log(x1) - math.log(x0))
    clamped = max(PITCH_MIN_DEG, min(PITCH_MAX_DEG, raw))
    return {"raw_deg": round(raw, 2),
            "pitch_deg": round(clamped, 2),
            "clamp_applied": abs(clamped - raw) > 0.01}


def derive_subject_occupancy(row):
    """Occupancy from the AI's own distance choice, or None
    when the row carries nothing to derive from (the gate then
    names subject_occupancy_target_pct for correction)."""
    if not isinstance(row, dict):
        return None
    return occupancy_from_distance_mult(
        row.get("camera_distance_mult"))


def clamp_push_profile(row):
    """Normalise the AI push-in profile to execution bounds.

    Rate +20-35%/s over 1-2.5s, accelerating curve, pull back
    after the push (janetto: push then always pull).  Missing
    fields derive from the AI's own preset/viewpoint choice
    (push_in present -> a mid profile; absent -> rate 0 = no
    added push, the pre-existing behaviour).  Returns the
    profile plus which fields were derived/clamped."""
    row = row if isinstance(row, dict) else {}
    derived, clamped = [], []
    # A derived rate only fires when push-in is the declared
    # primary emphasis (single-emphasis principle); a push_in
    # preset with another primary already moves the 3D camera
    # and must not gain a second zoom emphasis by derivation.
    # An explicitly AI-chosen rate is always honoured.
    wants_push = row.get("emphasis_primary") == "push_in"
    rate = row.get("push_in_rate_pct_per_s")
    if _is_number(rate):
        rate = float(rate)
        if rate > 0:
            c = max(PUSH_RATE_RANGE[0],
                    min(PUSH_RATE_RANGE[1], rate))
            if c != rate:
                clamped.append("push_in_rate_pct_per_s")
            rate = c
    else:
        rate = PUSH_DERIVED_RATE if wants_push else 0.0
        derived.append("push_in_rate_pct_per_s")
    dur = row.get("push_in_duration_s")
    if _is_number(dur):
        dur = float(dur)
        c = max(PUSH_DURATION_RANGE[0],
                min(PUSH_DURATION_RANGE[1], dur))
        if c != dur:
            clamped.append("push_in_duration_s")
        dur = c
    else:
        dur = PUSH_DEFAULT_DURATION_S
        derived.append("push_in_duration_s")
    curve = row.get("push_in_curve")
    if curve not in VALID_PUSH_CURVES:
        curve = "accelerate"
        derived.append("push_in_curve")
    pull = row.get("pull_back_after_push")
    if not isinstance(pull, bool):
        pull = True
        derived.append("pull_back_after_push")
    return {"push_in_rate_pct_per_s": round(rate, 2),
            "push_in_duration_s": round(dur, 2),
            "push_in_curve": curve,
            "pull_back_after_push": pull,
            "_derived_fields": derived,
            "_clamped_fields": clamped}


def emphasis_strong_systems(row):
    """Kill-moment emphasis systems that are actually strong
    in this row (single-emphasis principle measurement).
    Thresholds sit above the ordinary AI row (shake 0.5,
    bloom 0.16, motion_blur low) so only real stacking of
    shake/blur/glow/colour/push counts; the fix130 execution
    caps (blur layers <=2, glow opacity <=0.18, shake cap)
    still apply at render regardless of this score."""
    row = row if isinstance(row, dict) else {}
    strong = []
    effs = set(_row_effective_kill_effects(row))
    if (_finite(row.get("shake"), 0.0) >= 1.0
            or row.get("shake_intensity") == "strong"):
        strong.append("shake")
    if (row.get("motion_blur") == "strong"
            or "radial_blur" in effs):
        strong.append("blur")
    if (_finite(row.get("bloom_opacity"), 0.0) > 0.18
            or effs & {"bloom_burst", "flash"}
            and _finite(row.get("flash_brightness"), 0.0)
            > 0.18):
        strong.append("glow")
    if (_finite(row.get("saturation"), 1.0) >= 1.14
            or effs & {"monochrome_flash", "color_invert"}):
        strong.append("color")
    if _finite(row.get("punch_strength"), 0.0) >= 0.22:
        strong.append("push_in")
    return strong


def derive_emphasis_primary(row):
    """Primary emphasis from the AI's own strongest system
    (or its declared kill effect family); 'none' when the
    shot is deliberately unemphasised (janetto default)."""
    strong = emphasis_strong_systems(row)
    if strong:
        return strong[0]
    effs = _row_effective_kill_effects(row)
    if effs and effs[0] != "none":
        fam = KILL_EFFECT_SYSTEMS.get(effs[0])
        if fam == "light":
            return "glow"
        if fam in ("lens", "spatial"):
            return "blur"
        if fam == "color":
            return "color"
    if row.get("camera_preset") == "push_in" or "push_in" in (
            row.get("viewpoint_sequence") or []):
        return "push_in"
    return "none"


def _singleton_groups(n):
    return [{"kill_positions": [i],
             "emphasis_positions": [i],
             "reason": "", "_derived": True}
            for i in range(max(0, n))]


def _clean_kill_order(value, n):
    order = []
    if isinstance(value, (list, tuple)):
        for idx in value:
            if isinstance(idx, bool) or not isinstance(
                    idx, (int, float)):
                continue
            idx = int(idx)
            if 0 <= idx < n and idx not in order:
                order.append(idx)
    return order if len(order) == n else []


def normalize_shot_groups(value, n, kill_order=None):
    """Battle-unit shot grouping contract.

    shot_groups partitions kill_order positions 0..n-1 into
    consecutive groups of 1-4 kills (1 = the existing
    1-kill-1-shot shape, which coexists).  emphasis_positions
    names which kill(s) inside the group get the kill-moment
    emphasis (AI choice; absent -> last kill, _derived).
    Returns (groups, problems, derived): absent value ->
    singletons derived (old plans), present-but-broken ->
    named problems for the correction retry.

    fix134: the real 4B writes the SAME grouping with kill
    candidate numbers instead of positions (montage_27 run 2,
    5/5 attempts: groups were contiguous slices of its own
    kill_order, e.g. [3,0,4,5]+[7,8,2,1]+[6]).  When the
    flattened kill_positions equal kill_order exactly, that
    is an equivalent spelling of the AI's own grouping, so
    translate candidate numbers to positions losslessly.
    Anything else stays a named correction problem."""
    n = max(0, int(n or 0))
    if value is None:
        return _singleton_groups(n), [], True
    if not isinstance(value, list) or not value:
        return _singleton_groups(n), ["shot_groups"], False
    groups, problems, seen = [], [], []
    for gi, raw in enumerate(value):
        if isinstance(raw, (list, tuple)):
            raw = {"kill_positions": list(raw)}
        if not isinstance(raw, dict):
            problems.append(f"shot_groups[{gi}]")
            continue
        pos = raw.get("kill_positions")
        if not isinstance(pos, list) or not pos or any(
                isinstance(p, bool)
                or not isinstance(p, (int, float))
                for p in pos):
            problems.append(
                f"shot_groups[{gi}].kill_positions")
            continue
        pos = [int(p) for p in pos]
        if len(pos) > SHOT_GROUP_MAX_KILLS:
            problems.append(
                f"shot_groups[{gi}].too_many_kills:"
                f"{len(pos)}>{SHOT_GROUP_MAX_KILLS}")
        if pos != list(range(pos[0], pos[0] + len(pos))):
            problems.append(
                f"shot_groups[{gi}].not_consecutive:{pos}")
        emph = raw.get("emphasis_positions")
        emph_derived = False
        if emph is None:
            emph = [pos[-1]]
            emph_derived = True
        elif (not isinstance(emph, list) or not emph
              or any(isinstance(p, bool)
                     or not isinstance(p, (int, float))
                     or int(p) not in pos for p in emph)):
            problems.append(
                f"shot_groups[{gi}].emphasis_positions")
            emph = [pos[-1]]
            emph_derived = True
        else:
            emph = sorted({int(p) for p in emph})
        seen.extend(pos)
        groups.append({
            "kill_positions": pos,
            "emphasis_positions": emph,
            "reason": str(raw.get("reason") or "")[:200],
            "_derived": False,
            "_emphasis_derived": emph_derived})
    if sorted(seen) != list(range(n)) or seen != sorted(seen):
        problems.append(
            f"shot_groups.partition:{seen}!=0..{n - 1}")
    if problems:
        order = _clean_kill_order(kill_order, n)
        raw_groups = value if isinstance(value, list) else []
        if order and seen == order and len(groups) == len(
                raw_groups) and all(
                1 <= len(g["kill_positions"])
                <= SHOT_GROUP_MAX_KILLS for g in groups):
            translated, pos = [], 0
            for g in groups:
                size = len(g["kill_positions"])
                positions = list(range(pos, pos + size))
                emph = [pos + g["kill_positions"].index(e)
                        for e in g["emphasis_positions"]
                        if e in g["kill_positions"]]
                translated.append({
                    "kill_positions": positions,
                    "emphasis_positions": (
                        sorted(set(emph)) or [positions[-1]]),
                    "reason": g["reason"],
                    "_derived": False,
                    "_emphasis_derived": not emph,
                    "_translated_from_kill_numbers": True})
                pos += size
            return translated, [], False
        # fix134b: mixed spellings (probe attempts wrote
        # [0,1,2]+[4,7,8]+[3,5,6]).  A valid grouping is
        # exactly a partition into consecutive ranges, so
        # the executable content of the AI's answer is its
        # group SIZES (shot count + kills per shot); the
        # numbers are a redundant encoding the 4B mixes up.
        # When sizes are 1-4 and sum to n, translate by
        # size.  Group structure stays the AI's decision.
        if len(groups) == len(raw_groups) and groups and all(
                1 <= len(g["kill_positions"])
                <= SHOT_GROUP_MAX_KILLS for g in groups) and sum(
                len(g["kill_positions"]) for g in groups) == n:
            translated, pos = [], 0
            for g in groups:
                size = len(g["kill_positions"])
                positions = list(range(pos, pos + size))
                emph = []
                for e in g["emphasis_positions"]:
                    if e in g["kill_positions"]:
                        emph.append(
                            pos + g["kill_positions"].index(e))
                    elif e in positions:
                        emph.append(e)
                translated.append({
                    "kill_positions": positions,
                    "emphasis_positions": (
                        sorted(set(emph)) or [positions[-1]]),
                    "reason": g["reason"],
                    "_derived": False,
                    "_emphasis_derived": not emph,
                    "_translated_from_group_sizes": True})
                pos += size
            return translated, [], False
        return _singleton_groups(n), problems, False
    return groups, [], False



def adjacent_group_candidates(kills, max_gap_s=25.0):
    """fix140: program presents only same-fight adjacent
    kill pairs (source-time gap<=25s); the AI chooses which
    pairs to group or none.  Presentation of feasible
    candidates is measurement, not a creative decision."""
    timed = sorted(
        ((float(k.get("time")), i) for i, k in
         enumerate(kills or []) if isinstance(k, dict)
         and _is_number(k.get("time"))))
    out = []
    for (t0, i), (t1, j) in zip(timed, timed[1:]):
        if 0 < t1 - t0 <= max_gap_s:
            out.append([i, j])
    return out


def group_candidate_material(kills, max_gap_s=25.0):
    """fix198: candidate pairs WITH the arithmetic the AI
    kept missing.  montage_44/45/46 attempt 1 all died on
    shot_groups_infeasible: group span 7.3s needs member
    durations summing >=10.1s, the AI allocated 8.5-9.5s
    on every retry because the prompt never stated the
    required sum per pair.  Presenting gap + required sum
    is measurement; which pairs to group stays AI judgment.
    """
    times = {}
    for i, k in enumerate(kills or []):
        if isinstance(k, dict) and _is_number(k.get("time")):
            times[i] = float(k["time"])
    parts = []
    for a, b in adjacent_group_candidates(kills, max_gap_s):
        gap = times[b] - times[a]
        # fix205 material: adjacent windows overlap in
        # match time when gap < pre+tail (~7s typical);
        # montage_48 replayed the same kill twice.  The
        # program dedups the audio, but grouping/short
        # tails avoid the repeat picture too.  AI decides.
        _ov = max(0.0, 7.0 - gap)
        parts.append(
            f"[{a},{b}]間隔{gap:.1f}秒"
            f"→束ねるなら2件のshot_duration_seconds合計"
            f"{gap + 2.8:.1f}秒以上"
            + (f"（単独だと窓重複約{_ov:.1f}秒で同じ音が"
               "2回流れる見込み）" if _ov > 0.5 else ""))
    return "、".join(parts) if parts else "なし"


def scene_repeat_metrics(result, kills):
    """fix212 pure: how many shot windows show the same
    source instant.  Aimin 2026-12-24: same scene flowing
    3 times is too much, 1-2 is enough.  Windows are
    [kill-pre, kill-pre+dur] per kill_order position;
    positions in one shot_group count as one appearance
    (one continuous shot).  Measurement only -- grouping,
    durations and order stay AI judgment."""
    result = result if isinstance(result, dict) else {}
    order = _clean_kill_order(result.get("kill_order"),
                              len(kills or []))
    edit = result.get("edit_plan") or []
    times = {}
    for i, k in enumerate(kills or []):
        if isinstance(k, dict) and _is_number(k.get("time")):
            times[i] = float(k["time"])
    windows = []
    for pos, ki in enumerate(order):
        if ki not in times:
            continue
        row = edit[pos] if pos < len(edit) \
            and isinstance(edit[pos], dict) else {}
        dur = _finite(row.get("shot_duration_seconds"), 5.5)
        pre = _finite(row.get("pre_kill_seconds"), 4.0)
        windows.append((pos, times[ki] - pre,
                        times[ki] - pre + max(0.1, dur)))
    # merge positions sharing a shot_group into one window
    grouped = {}
    for g in result.get("shot_groups") or []:
        if isinstance(g, dict):
            poss = [q for q in (g.get("kill_positions")
                                or [])
                    if isinstance(q, (int, float))
                    and not isinstance(q, bool)]
            if len(poss) >= 2:
                for q in poss:
                    grouped[int(q)] = tuple(sorted(
                        int(x) for x in poss))
    merged = {}
    for pos, a, b in windows:
        key = grouped.get(pos, (pos,))
        if key in merged:
            merged[key] = (min(merged[key][0], a),
                           max(merged[key][1], b))
        else:
            merged[key] = (a, b)
    spans = sorted(merged.values())
    events = []
    for a, b in spans:
        events.append((a, 1))
        events.append((b, -1))
    events.sort(key=lambda e: (e[0], e[1]))
    count = 0
    max_count = 0
    overlap2 = 0.0
    overlap3 = 0.0
    triple = []
    prev_t = None
    for t, delta in events:
        if prev_t is not None and t > prev_t:
            if count >= 2:
                overlap2 += t - prev_t
            if count >= 3:
                overlap3 += t - prev_t
                triple.append((round(prev_t, 2),
                               round(t, 2)))
        count += delta
        max_count = max(max_count, count)
        prev_t = t
    return {"max_appearances": max_count,
            "overlap2_s": round(overlap2, 2),
            "overlap3_s": round(overlap3, 2),
            "triple_intervals": triple,
            "windows_n": len(spans)}


def scene_repeat_problems(result, kills):
    """fix212 named re-question problems when the same
    source instant would appear in >=3 shot windows.
    Caller re-questions once, then WARN-accepts AI
    judgment (diversity-gate type); the program never
    silently drops or merges an AI choice."""
    m = scene_repeat_metrics(result, kills)
    if m["max_appearances"] >= 3 and m["overlap3_s"] > 0.05:
        iv = m["triple_intervals"][:3]
        return ["scene_repeat3:同じ場面が3回映る区間"
                f"{iv}（重複{m['overlap3_s']}秒）。"
                "同じ場面は1回か2回まで: 連続キルを束ねる/"
                "shot_durationやpre_killを短くする/順番を"
                "変える、のどれかはあなたの判断で直すこと"]
    return []


def scene_repeat_material(kills):
    """fix212 AI material: kill triples close enough that
    singleton windows would show the same scene 3 times
    (typical dur5.5/pre4 arithmetic, stated as estimate)."""
    times = [(float(k["time"]), i)
             for i, k in enumerate(kills or [])
             if isinstance(k, dict)
             and _is_number(k.get("time"))]
    times.sort()
    parts = []
    for (t0, a), (t1, b), (t2, c) in zip(
            times, times[1:], times[2:]):
        span = t2 - t0
        if span < 5.5:
            parts.append(
                f"[{a},{b},{c}]3連続キル間隔合計{span:.1f}秒"
                "→単独窓だと同じ場面が3回映る見込み"
                "（同じ場面は1回か2回まで。束ねるか尺を"
                "短くするかはあなたの判断）")
    return "、".join(parts) if parts else "なし"


def groups_from_group_pairs(result, kills):
    """Translate AI-chosen group_pairs (kill candidate
    numbers) into a valid shot_groups partition of
    kill_order positions.  Pairs that are not adjacent in
    kill_order, overlap, or are not presented candidates
    are dropped (logged by caller via actions), so an
    invalid partition is structurally impossible and never
    burns a correction retry (montage_29 global x5)."""
    result = result if isinstance(result, dict) else {}
    order = _clean_kill_order(result.get("kill_order"),
                              len(kills or []))
    n = len(order)
    if not n:
        return None, []
    cand = {tuple(p) for p in adjacent_group_candidates(kills)}
    pos_of = {k: p for p, k in enumerate(order)}
    chosen, used, actions = [], set(), []
    for raw in result.get("group_pairs") or []:
        if not (isinstance(raw, (list, tuple))
                and len(raw) == 2):
            actions.append(f"drop_pair:{raw!r}")
            continue
        a, b = raw
        if (isinstance(a, bool) or isinstance(b, bool)
                or not isinstance(a, (int, float))
                or not isinstance(b, (int, float))):
            actions.append(f"drop_pair:{raw!r}")
            continue
        a, b = int(a), int(b)
        if (a, b) not in cand and (b, a) not in cand:
            actions.append(f"drop_pair_not_candidate:[{a},{b}]")
            continue
        if a in used or b in used:
            actions.append(f"drop_pair_overlap:[{a},{b}]")
            continue
        pa, pb = pos_of.get(a), pos_of.get(b)
        if pa is None or pb is None or abs(pa - pb) != 1:
            actions.append(
                f"drop_pair_not_adjacent_in_order:[{a},{b}]")
            continue
        chosen.append(sorted((pa, pb)))
        used |= {a, b}
    groups, p = [], 0
    starts = {c[0]: c for c in chosen}
    while p < n:
        if p in starts:
            c = starts[p]
            groups.append({
                "kill_positions": c,
                "emphasis_positions": [c[-1]],
                "reason": "AI group_pairs choice",
                "_derived": False,
                "_emphasis_derived": True})
            p += 2
        else:
            groups.append({
                "kill_positions": [p],
                "emphasis_positions": [p],
                "reason": "AI group_pairs: singleton",
                "_derived": False,
                "_emphasis_derived": True})
            p += 1
    return groups, actions


def normalize_dominant_color_plan(value, n):
    """Per-position dominant colour allocation from the
    global plan.  Absent -> (None, [], True) derived/none;
    present must be n valid colours (list of names or of
    {dominant_color} rows)."""
    n = max(0, int(n or 0))
    if value is None:
        return None, [], True
    if not isinstance(value, list) or len(value) != n:
        return None, [f"dominant_color_plan.length:"
                      f"{len(value) if isinstance(value, list) else 'x'}!={n}"], False
    plan, problems = [], []
    for i, raw in enumerate(value):
        color = raw.get("dominant_color") if isinstance(
            raw, dict) else raw
        if color not in VALID_DOMINANT_COLORS:
            problems.append(
                f"dominant_color_plan[{i}]:{color}")
            color = None
        plan.append(color)
    if problems:
        return None, problems, False
    return plan, [], False


def normalize_finale_style(value):
    """finale_style: climax (last kill biggest, the old
    premise) vs lingering/hero_hold/pull_back_fade (LTK:
    credits + hero tracking shot, quiet close).  Independent
    of kill_order_roles: the outro role stays outro either
    way, only the closing treatment changes."""
    if value is None:
        return "climax", True, []
    if value not in VALID_FINALE_STYLES:
        return None, False, [f"finale_style:{value}"]
    return value, False, []


def _group_allocated_seconds(result, positions):
    edit = (result or {}).get("edit_plan") or []
    total = 0.0
    for pos in positions:
        if pos >= len(edit) or not isinstance(edit[pos], dict):
            return None
        d = _finite(edit[pos].get("shot_duration_seconds"),
                    None)
        if d is None:
            return None
        total += max(3.2, min(15.0, d))
    return total


def group_feasibility_problems(result, kills):
    """fix138: a shot_group executes as ONE continuous
    filmed shot, so its kills must be one fight in source
    time: kill times strictly increasing in kill_order and
    span <=25s.  montage_27 grouped kills minutes apart;
    every group fell back to cutless joins and the plan
    metrics (5 shots/15s) never matched the output
    (9 shots/5.56s).  Named problems -> correction retry;
    the AI regroups (grouping stays its judgment)."""
    result = result if isinstance(result, dict) else {}
    order = result.get("kill_order") or []
    n = len(order)
    groups, gprob, _gd = normalize_shot_groups(
        result.get("shot_groups"), n, kill_order=order)
    if gprob:
        return []
    times = [_finite((k or {}).get("time"), None)
             if isinstance(k, dict) else None
             for k in (kills or [])]
    problems = []
    for gi, g in enumerate(groups):
        pos = g["kill_positions"]
        if len(pos) < 2:
            continue
        kt = [times[order[p]] for p in pos
              if p < n and isinstance(order[p], int)
              and 0 <= order[p] < len(times)]
        if len(kt) != len(pos) or any(
                t is None for t in kt):
            continue
        if any(kt[j + 1] <= kt[j]
               for j in range(len(kt) - 1)):
            problems.append(
                f"shot_groups_infeasible[{gi}]:"
                f"kill_times_not_increasing{kt}")
        elif kt[-1] - kt[0] <= 25.0 \
                and _group_allocated_seconds(result, pos) is not None \
                and kt[-1] - kt[0] + 2.8 \
                > _group_allocated_seconds(result, pos):
            # fix139: montage_28 group[4,5] span ~20s but
            # edit_plan allocated 7.5+7.5=15s, so execution
            # silently cutless-joined.  Name it: the AI
            # either allocates enough seconds (member
            # durations may go to 15s) or splits.
            problems.append(
                f"shot_groups_infeasible[{gi}]:"
                f"allocated{_group_allocated_seconds(result, pos):.1f}s"
                f"<span{kt[-1] - kt[0]:.1f}s+2.8"
                "（edit_plan尺を増やすか単独shotに）")
        elif kt[-1] - kt[0] > 25.0:
            problems.append(
                f"shot_groups_infeasible[{gi}]:"
                f"source_span{kt[-1] - kt[0]:.0f}s>25s"
                "（別戦闘は束ねず単独shotに）")
    return problems


def split_infeasible_groups(result, kills):
    """Completion-first reconcile: after correction retries,
    split only the infeasible groups into singletons so
    plan metrics equal execution.  Returns (result,
    actions); feasible AI groups are untouched."""
    import copy as _copy
    result = _copy.deepcopy(result)
    order = result.get("kill_order") or []
    groups, gprob, _gd = normalize_shot_groups(
        result.get("shot_groups"), len(order),
        kill_order=order)
    if gprob:
        return result, []
    bad = set()
    for prob in group_feasibility_problems(result, kills):
        try:
            bad.add(int(prob.split("[")[1].split("]")[0]))
        except (IndexError, ValueError):
            pass
    if not bad:
        return result, []
    new_groups, actions = [], []
    for gi, g in enumerate(groups):
        if gi in bad and len(g["kill_positions"]) > 1:
            actions.append(
                f"split_group{gi}{g['kill_positions']}")
            for p in g["kill_positions"]:
                new_groups.append({
                    "kill_positions": [p],
                    "emphasis_positions": [p],
                    "reason": "fix138 infeasible split"})
        else:
            new_groups.append(g)
    result["shot_groups"] = new_groups
    return result, actions


def reconcile_global_problems(result, kills, problems):
    """fix239: mixed completion-first reconcile.

    montage_60 attempt1 global ended with
    shot_groups_infeasible x3 + scene_repeat3.  Each kind
    alone already reconciled (fix138 split infeasible
    groups to singletons; fix212/217 WARN-accept scene /
    music after the named re-question), but the mixed set
    matched neither branch and stopped the run.  When
    every remaining problem is one of those kinds, split
    only the infeasible groups and WARN-accept the rest;
    the AI plan otherwise stands.  Any other problem
    (kill_order, structure, ...) is returned untouched.
    Returns (result, actions, remaining_problems)."""
    problems = [str(x) for x in (problems or [])]
    if not problems:
        return result, [], []
    soft = [x for x in problems
            if x.startswith("scene_repeat3")
            or x.startswith("music_peak_")]
    infeasible = [x for x in problems
                  if x.startswith("shot_groups_infeasible")]
    if len(soft) + len(infeasible) != len(problems):
        return result, [], problems
    actions = []
    if infeasible:
        result, split_actions = split_infeasible_groups(
            result, kills)
        actions.append(
            "infeasible groups split to singletons: "
            f"{split_actions}")
    if soft:
        actions.append(
            "WARN accept AI judgment after re-question: "
            + "; ".join(soft))
    return result, actions, []


def dominant_color_soft_notes(plan):
    """fix154 soft notes (was fix145 hard gate).  Aimin
    janetto method: AI-chosen consistent base grade, per-shot
    dominant hue only at climax -- so a plan that is mostly
    one colour is legitimate base consistency, not a defect.
    montage_34 global attempts chose red 90% then cyan 70%
    and the old gate (unique>=3, ratio<=0.40, no 3-in-row)
    stopped the run.  These are log-only [DIVERSITY-SOFT]
    notes now; structural validity (valid colour values,
    plan length) stays in normalize_dominant_color_plan."""
    plan = [c for c in (plan or []) if c]
    n = len(plan)
    if n < 3:
        return []
    problems = []
    if len(set(plan)) < 3:
        problems.append(
            f"dominant_color_unique<3({len(set(plan))})")
    for colour in sorted(set(plan)):
        ratio = plan.count(colour) / n
        if ratio > 0.4:
            problems.append(
                f"dominant_color_max_ratio:{colour}="
                f"{ratio:.2f}>0.40")
    for i in range(2, n):
        if plan[i] == plan[i - 1] == plan[i - 2]:
            problems.append(
                f"dominant_color_3inrow:{plan[i]}@{i}")
            break
    return problems


def dominant_color_gate_problems(plan):
    """fix154: diversity alone never hard-stops; soft notes
    live in dominant_color_soft_notes for logging."""
    return []


def normalize_base_grade(value):
    """fix153 colour (Aimin, janetto method): the global
    AI chooses ONE base grade for the whole video
    (base LUT + dominant-colour family); per-shot hue
    shifts are climax accents only.  Soft guidance:
    absent/invalid base_grade never stops a run and is
    never invented by the program."""
    if isinstance(value, str) and value in VALID_LUTS:
        return {"lut": value, "dominant_family": [],
                "reason": ""}
    if not isinstance(value, dict):
        return None
    lut = value.get("lut") or value.get("base_lut")
    family = value.get("dominant_family") or \
        value.get("family") or []
    if isinstance(family, str):
        family = [family]
    family = [c for c in (family or [])
              if c in VALID_DOMINANT_COLORS][:3]
    if lut not in VALID_LUTS and not family:
        return None
    # fix215: one fixed base saturation/contrast for all
    # shots when the AI declares them in base_grade.
    _sat = value.get("saturation")
    _con = value.get("contrast")
    return {"lut": lut if lut in VALID_LUTS else None,
            "dominant_family": family,
            "saturation": (round(max(SATURATION_BASE_RANGE[0],
                min(SATURATION_BASE_RANGE[1],
                float(_sat))), 3) if _is_number(_sat)
                else None),
            "contrast": (round(max(CONTRAST_RANGE[0],
                min(CONTRAST_RANGE[1],
                float(_con))), 3) if _is_number(_con)
                else None),
            "reason": str(value.get("reason") or "")[:200]}


def _colour_row_value(row, *keys):
    if not isinstance(row, dict):
        return None
    for key in keys:
        if row.get(key):
            return row.get(key)
    direction = row.get("ai_direction")
    if isinstance(direction, dict):
        for key in keys:
            if direction.get(key):
                return direction.get(key)
    return None


def color_base_metrics(rows, base_grade=None,
                       dominant_plan=None):
    """fix153 soft colour-scatter measurement ([COLOR_BASE]).

    Accepts director rows (lut/dominant_color), one_click
    shots (ai_lut/ai_dominant_color) and direction shots
    (ai_direction.*).  scatter_soft is a log flag only:
    colour scatter never hard-stops (AI judgment final,
    dominant_color gates unchanged).  montage_33
    (LUT sun5/greencut3/warm2, dominant 7 unique) flags
    soft; a janetto-style base+accent plan does not."""
    from collections import Counter as _C
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    base = normalize_base_grade(base_grade)
    luts = [v for v in (_colour_row_value(
        r, "lut", "ai_lut") for r in rows)
        if v in VALID_LUTS]
    doms = [v for v in (_colour_row_value(
        r, "dominant_color", "ai_dominant_color")
        for r in rows) if v in VALID_DOMINANT_COLORS]
    if not doms and dominant_plan:
        doms = [c for c in dominant_plan
                if c in VALID_DOMINANT_COLORS]
    lut_counts = dict(_C(luts))
    dom_counts = dict(_C(doms))
    base_lut = (base or {}).get("lut")
    if not base_lut and lut_counts:
        base_lut = _C(luts).most_common(1)[0][0]
    base_ratio = (lut_counts.get(base_lut, 0) / len(luts)
                  if luts and base_lut else None)
    family = (base or {}).get("dominant_family") or []
    accent_ratio = None
    if family and doms:
        accent_ratio = sum(
            1 for c in doms if c not in family) / len(doms)
    reasons = []
    if len(lut_counts) >= 3:
        reasons.append(f"lut_unique={len(lut_counts)}>=3")
    if base_ratio is not None and len(luts) >= 4 \
            and base_ratio < 0.6:
        reasons.append(
            f"base_lut_ratio={base_ratio:.2f}<0.60")
    if len(dom_counts) >= 5:
        reasons.append(
            f"dominant_unique={len(dom_counts)}>=5")
    if accent_ratio is not None and accent_ratio > 0.4:
        reasons.append(
            f"accent_ratio={accent_ratio:.2f}>0.40")
    bars = [v for v in (_colour_row_value(
        r, "cinema_bar_fraction",
        "ai_cinema_bar_fraction") for r in rows)
        if _is_number(v)]
    return {
        "base_grade": base, "base_lut": base_lut,
        "lut_counts": lut_counts,
        "lut_unique": len(lut_counts),
        "base_lut_ratio": (round(base_ratio, 3)
                           if base_ratio is not None
                           else None),
        "dominant_counts": dom_counts,
        "dominant_unique": len(dom_counts),
        "accent_ratio": (round(accent_ratio, 3)
                         if accent_ratio is not None
                         else None),
        "cinema_bar_mean": (round(sum(bars) / len(bars), 3)
                            if bars else None),
        "scatter_soft": bool(reasons),
        "scatter_reasons": reasons,
    }


def color_base_note(global_plan):
    """fix153 shot-prompt colour guidance (soft, AI final)."""
    base = normalize_base_grade(
        (global_plan or {}).get("base_grade"))
    if base:
        head = (f"base_lut={base.get('lut')} "
                f"base_family={base.get('dominant_family')}")
    else:
        head = "base_grade未宣言（全体で1つの色味に寄せる）"
    return ("- 色ベース（全体統一）: "
            f"{head}。通常はlutをベースに維持し色味を"
            "バラバラにしない。差し色はclimax/hot/finaleだけ。"
            "シネマ枠はおしゃれさのため通常維持"
            "（目安0.06前後）")


def composition_problems(result, n_shots=None):
    """Named composition violations (scoring/hint level,
    except structural breaks which the caller also treats as
    correction problems).  Dominant-colour consistency is
    soft log only (fix154 janetto base+accent); grouped plan
    average cut interval >=10s is the janetto target (9 kills
    -> 3-5 shots), flagged when the AI's own grouping/edit
    durations average below it."""
    result = result if isinstance(result, dict) else {}
    order = result.get("kill_order") or []
    n = int(n_shots) if _is_number(n_shots) else len(order)
    problems = []
    groups, gprob, gderived = normalize_shot_groups(
        result.get("shot_groups"), n, kill_order=order)
    problems += gprob
    plan, cprob, _ = normalize_dominant_color_plan(
        result.get("dominant_color_plan"), n)
    problems += cprob
    _style, _sderived, sprob = normalize_finale_style(
        result.get("finale_style"))
    problems += sprob
    if plan:
        # fix154: colour consistency is soft log only.
        problems += [f"soft:{x}" for x in
                     dominant_color_soft_notes(plan)]
    if not gderived and not gprob and n >= 6:
        edit = result.get("edit_plan") or []
        durs = [_finite((e or {}).get(
            "shot_duration_seconds"), 0.0)
            for e in edit if isinstance(e, dict)]
        if len(durs) == n and groups:
            avg = sum(durs) / len(groups)
            if avg < 10.0:
                problems.append(
                    f"cut_interval_avg<10s({avg:.1f}s,"
                    f"{len(groups)}shots/{n}kills)")
    # fix133 soft statistical targets (never hard-stop)
    problems += unit_shot_soft_problems(result)
    return problems



def _percentile(values, q):
    """Linear-interpolation percentile (q in 0..1)."""
    vals = sorted(values)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    pos = q * (len(vals) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


# fix133 colour buckets over VALID_DOMINANT_COLORS.
# janetto measured red44/blue33/green22; our vocabulary has
# no plain blue/green, so cyan counts as blue and teal as
# green (documented mapping, metrics only).
_COLOUR_BUCKETS = {
    "warm_red": ("red", "orange", "gold"),
    "blue": ("cyan", "violet"),
    "green_teal": ("teal",),
    "neutral": ("white", "mono"),
}
_CATEGORY_BY_ROLE = {
    "intro": "opening", "build": "normal", "drop": "normal",
    "climax": "skillshot", "outro": "finale",
}
UNIT_SHOT_TARGETS = {
    "shot_length_median_s": 20.0,
    "shot_length_typical_s": (12.0, 30.0),
    "shot_length_min_s": 6.0,
    "shot_length_max_s": 45.0,
    "peak_position": 0.75,
    "peak_position_range": (0.65, 0.85),
    "green_teal_max_ratio": 0.35,
    "category_mix": {"opening": 0.18, "normal": 0.30,
                     "skillshot": 0.30, "finale": 0.22},
}


def _group_durations(result, groups):
    edit = [e for e in (result.get("edit_plan") or [])
            if isinstance(e, dict)]
    durs = [_finite(e.get("shot_duration_seconds"), 0.0)
            for e in edit]
    return edit, durs, [
        sum(durs[pos] for pos in g["kill_positions"]
            if pos < len(durs)) for g in groups]


def _kill_time_in_shot_ratios(result, groups):
    """Peak-kill offset / group duration per shot.

    Assumption (fix133): the peak kill is the last
    emphasis_positions entry, else the group's last kill;
    its moment is the durations before it inside the group
    plus its own pre_kill_seconds.  janetto/lolnam unit
    shots both measured peak position median 0.75."""
    edit, durs, group_durs = _group_durations(result, groups)
    ratios = []
    for g, total in zip(groups, group_durs):
        positions = g["kill_positions"]
        if not positions or total <= 0:
            continue
        emph = [x for x in (g.get("emphasis_positions")
                            or []) if x in positions]
        peak = emph[-1] if emph else positions[-1]
        offset = sum(durs[pos] for pos in positions
                     if pos < peak and pos < len(durs))
        if peak < len(edit):
            offset += _finite(
                edit[peak].get("pre_kill_seconds"), 0.0)
        ratios.append(round(min(max(offset / total, 0.0),
                                1.0), 3))
    return ratios


def unit_shot_soft_problems(result):
    """fix133 statistical targets as soft problems.

    Scoring/logging only: callers must not hard-stop or
    correction-retry on these (completion-first).  Small
    plans (<4 kills) are exempt from ratio terms."""
    result = result if isinstance(result, dict) else {}
    m = composition_metrics(result)
    problems = []
    n = m["kill_count"]
    med = m["shot_length_median_s"]
    if med is not None and n >= 4:
        lo, hi = UNIT_SHOT_TARGETS["shot_length_typical_s"]
        if not lo <= med <= hi:
            problems.append(
                f"plan_shot_length_target:median{med}s"
                f" outside{lo:.0f}-{hi:.0f}s")
    if (m["shot_length_min_s"] is not None
            and m["shot_length_min_s"]
            < UNIT_SHOT_TARGETS["shot_length_min_s"]):
        problems.append(
            f"plan_min_shot_seconds:"
            f"{m['shot_length_min_s']}s<6s")
    if (m["shot_length_max_s"] is not None
            and m["shot_length_max_s"]
            > UNIT_SHOT_TARGETS["shot_length_max_s"]):
        problems.append(
            f"plan_shot_length_target:max"
            f"{m['shot_length_max_s']}s>45s")
    peak = m["kill_time_in_shot_median"]
    if peak is not None and n >= 4:
        lo, hi = UNIT_SHOT_TARGETS["peak_position_range"]
        if not lo <= peak <= hi:
            problems.append(
                f"plan_peak_position_75:median{peak}"
                f" outside{lo}-{hi}")
    green = (m["dominant_colour_ratios"] or {}).get(
        "green_teal")
    if (green is not None and n >= 6
            and green > UNIT_SHOT_TARGETS[
                "green_teal_max_ratio"]):
        problems.append(
            f"plan_color_palette_style:green_teal{green}"
            f">{UNIT_SHOT_TARGETS['green_teal_max_ratio']}")
    if n >= 6 and m["internal_cuts_per_shot"] is not None \
            and m["internal_cuts_per_shot"] > 2.0:
        problems.append(
            f"plan_internal_cut_budget:"
            f"{m['internal_cuts_per_shot']}/shot")
    return problems


def unit_shot_soft_score(result):
    """Weighted soft-violation score (lower is closer to
    the measured unit-shot distribution).  Used for
    logging/metrics and least-violating comparison only."""
    weights = {
        "plan_shot_length_target": 3,
        "plan_min_shot_seconds": 3,
        "plan_peak_position_75": 2,
        "plan_color_palette_style": 2,
        "plan_internal_cut_budget": 1,
    }
    problems = unit_shot_soft_problems(result)
    return {
        "score": sum(weights.get(x.split(":")[0], 1)
                     for x in problems),
        "problems": problems,
    }


def composition_metrics(result):
    """Measured composition summary for logs/direction JSON."""
    result = result if isinstance(result, dict) else {}
    order = result.get("kill_order") or []
    n = len(order) or len(result.get("edit_plan") or [])
    groups, _p, gderived = normalize_shot_groups(
        result.get("shot_groups"), n, kill_order=order)
    plan, _cp, _cd = normalize_dominant_color_plan(
        result.get("dominant_color_plan"), n)
    style, sderived, _sp = normalize_finale_style(
        result.get("finale_style"))
    edit = result.get("edit_plan") or []
    durs = [_finite((e or {}).get("shot_duration_seconds"),
                    0.0) for e in edit if isinstance(e, dict)]
    total = sum(durs)
    _e, _d, group_durs = _group_durations(result, groups)
    group_durs = [d for d in group_durs if d > 0]
    ratios = _kill_time_in_shot_ratios(result, groups)
    colour_ratios = None
    if plan:
        colour_ratios = {
            bucket: round(
                sum(1 for c in plan if c in colours)
                / len(plan), 3)
            for bucket, colours in _COLOUR_BUCKETS.items()}
    roles = [r.get("role") for r in
             _normalized_kill_order_reasons(
                 result, result.get("kill_order") or [])]
    category_ratios = None
    cats = [_CATEGORY_BY_ROLE[r] for r in roles
            if r in _CATEGORY_BY_ROLE]
    if cats:
        category_ratios = {
            c: round(cats.count(c) / len(cats), 3)
            for c in ("opening", "normal", "skillshot",
                      "finale")}
    def _r(v):
        return round(v, 2) if v is not None else None
    return {
        "kill_count": n,
        "shot_count": len(groups),
        "group_sizes": [len(g["kill_positions"])
                        for g in groups],
        "shot_groups_derived": gderived,
        "avg_cut_interval_s": (round(total / len(groups), 2)
                               if groups and total else None),
        "dominant_color_plan": plan,
        "dominant_color_unique": (len(set(plan))
                                  if plan else None),
        "finale_style": style,
        "finale_style_derived": sderived,
        # fix133 unit-shot statistics (soft targets)
        "shot_length_median_s": _r(_percentile(
            group_durs, 0.5)),
        "shot_length_min_s": _r(min(group_durs)
                                if group_durs else None),
        "shot_length_max_s": _r(max(group_durs)
                                if group_durs else None),
        "shot_length_p25_s": _r(_percentile(
            group_durs, 0.25)),
        "shot_length_p75_s": _r(_percentile(
            group_durs, 0.75)),
        "kills_per_shot": (round(n / len(groups), 2)
                           if groups and n else None),
        "kill_time_in_shot_ratios": ratios,
        "kill_time_in_shot_median": (
            round(_percentile(ratios, 0.5), 3)
            if ratios else None),
        "peak_position_assumption":
            "emphasis-or-last kill at pre_kill offset",
        "dominant_colour_ratios": colour_ratios,
        "category_ratios": category_ratios,
        "category_mix_note":
            "training-frame sampling ratio, soft only",
        "internal_cuts_per_shot": (
            round(max(0, n - len(groups)) / len(groups), 2)
            if groups and n else None),
        "unit_shot_targets": {
            "shot_length_median_s": 20.0,
            "shot_length_typical_s": [12.0, 30.0],
            "peak_position": 0.75,
        },
    }


def onset_dense_windows(analysis, top=3):
    """Measured onset-concentration windows (music mountain
    sections) for push-in synchronisation: the AI is told
    where onsets cluster so the push-in interval can overlap
    the mountain instead of only landing on a beat grid.
    Uses analysis onset_times when present, else the positive
    derivative of the 2Hz energy curve as an onset proxy.
    Returns [{start_s, end_s, density}] strongest first."""
    analysis = analysis if isinstance(analysis, dict) else {}
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    onsets = [float(t) for t in (
        analysis.get("onset_times")
        or analysis.get("onsets") or [])
        if _is_number(t) and 0.0 <= float(t) <= total]
    win = 2.5
    scores = []
    if len(onsets) >= 4:
        t = 0.0
        while t + win <= total + 0.01:
            cnt = sum(1 for o in onsets if t <= o < t + win)
            scores.append((cnt / win, t))
            t += 0.5
    else:
        curve = [_finite(v, 0.5) for v in (
            analysis.get("energy_curve") or [])]
        if len(curve) < 8 or total <= 0:
            return []
        step = total / len(curve)
        deriv = [0.0] + [max(0.0, curve[i] - curve[i - 1])
                         for i in range(1, len(curve))]
        span = max(1, int(round(win / step)))
        for i in range(0, len(curve) - span + 1):
            scores.append((sum(deriv[i:i + span]), i * step))
    if not scores:
        return []
    vals = sorted(s for s, _t in scores)
    median = vals[len(vals) // 2]
    peak = vals[-1]
    if peak <= 0 or peak <= median * 1.5:
        return []
    out = []
    for score, t in sorted(scores, reverse=True):
        if score < peak * 0.6:
            break
        if any(abs(t - w["start_s"]) < win for w in out):
            continue
        out.append({"start_s": round(t, 2),
                    "end_s": round(t + win, 2),
                    "density": round(score, 3)})
        if len(out) >= top:
            break
    return sorted(out, key=lambda w: w["start_s"])

# fix125 prompt shortening: per-shot calls are stateless, so the
# full janetto doc + catalog (4415 chars of a ~9045-char shot
# prompt) cannot simply be dropped on later shots.  The compact
# forms keep every numeric rule and every technique id (the
# catalog is generated from TECHNIQUE_SYSTEMS so no id can be
# lost) and drop only repeated explanation.  Full forms stay in
# the Phase-1 global / legacy master prompts.
JANETTO_STYLE_DOC_COMPACT = """\
# 参考スタイル: じゃねっとさん実測+lolnam撮影。派手な盛りでなく引いたワイドで
# 位置関係を読ませ、スキル/キルの山場だけ寄るか色を転ばせ、すぐ引く。
- 占有率(画面高比): ワイド4-8%(5-7割)/追走8-15%/スキル・キル寄り15-25%
  (通常ピーク10-22%)/ヒーロー25-50%は1本1回。主人公だけのアップ禁止、2人と戦闘が読める画。
- 俯角: ワイド50-65/ミディアム40-55/寄り25-40度。寄る=俯角を下げ、引く=上げる。
  基準56度前後、山場20度級。FOV40固定、寄り引きはカメラ位置移動。
- カット: 1戦闘ワンカット志向、場所・局面が変わる時だけ(16-55秒で0-2回)。
  音ハメのカット/キルはビート・ダウンビート、戦闘を細切れにしない。
- 動き: 常時緩く動く。回り込み中央値2.1度/秒、上限2.5度/秒・一方向、逆回転なし。
  山場の寄り+20-35%/秒を1-2.5秒、引き-20--47%/秒。寄った後は引いて結果を見せる。
- 山場: 寄りゼロ+放射ブラー/発光1発も主流。強調順 寄り>スキルVFX発光>周辺ブラー>白フラッシュ。
  全面色転びは1ショット1支配色相。色は地面を低彩度に沈め川/空ティールとスキル光だけ高彩度。
  黒を持ち上げ白霧で奥行き。紫一色は色転びの山場だけ。
- 終わり: 決め画保持2-4秒/引きの余韻/霧・ブラーフェード0.5-1.5秒。ブツ切り禁止。
  フィナーレはスロー+俯瞰+暖色。HUDなし、HPバーのみ、キル文字なし。
- スピードランプ: 移動1.20-1.35x→キル0.55-0.65x→余韻1.0x(0.50未満の極端スロー禁止)。
- 構成の型: 俯瞰導入→スキル/Rで急接近→ローアングル+スロー→俯瞰復帰→ドロップで急ズーム
  →シェイク/回転ブラー近接→終盤ズーム引き+フラッシュ。音ハメは山場だけ強く連打しない。
- 開始の型: 俯瞰遠距離ワンカット→緩やかに寄る→スキルで急push-in+ブラー→強拍カットで
  ローアングル近接+強いスロー→着弾で俯瞰復帰+フラッシュ。
- 却下済み: キル文字、フィルムグレイン、between()点滅、定数CA、過剰shake、mpdecimate、
  チーズSFX、スマートカット、暗いビネット。
"""


def pearson_corr(pairs):
    """Pearson r for [(x, y), ...]; None when undefined."""
    pts = [(float(a), float(b)) for a, b in (pairs or [])
           if _is_number(a) and _is_number(b)]
    if len(pts) < 3:
        return None
    mx = sum(a for a, _ in pts) / len(pts)
    my = sum(b for _, b in pts) / len(pts)
    den = (sum((a - mx) ** 2 for a, _ in pts)
           * sum((b - my) ** 2 for _, b in pts)) ** 0.5
    if not den:
        return None
    return round(sum((a - mx) * (b - my) for a, b in pts) / den, 3)


def _shot_intensity(row):
    tier = {"quiet": 0.0, "medium": 0.25, "hot": 0.5}.get(
        row.get("tier"), 0.25)
    return ((1.35 - _finite(row.get("camera_distance_mult"), 1.1))
            + _finite(row.get("skillshot_emphasis"), 0.0) + tier)


def energy_alignment_problems(shots, contexts):
    """fix125: measured section/energy vs the AI's staging.

    climax/drop staged quiet (or emphasis < 0.4), a quiet/intro
    shot staged hot+max emphasis, a non-hot finale, and a
    negative energy-vs-intensity correlation are named retry
    targets.  The program never restages a shot itself."""
    rows = [r for r in (shots or []) if isinstance(r, dict)]
    ctxs = [c if isinstance(c, dict) else {}
            for c in (contexts or [])]
    problems = []
    for i, row in enumerate(rows):
        ctx = ctxs[i] if i < len(ctxs) else {}
        key = ctx.get("section_key")
        emph = _finite(row.get("skillshot_emphasis"), 0.0)
        if key in ("climax", "drop") and (
                row.get("tier") == "quiet" or emph < 0.4):
            problems.append(
                f"shot-{i + 1:03d}:energy_{key}_low"
                f"(tier={row.get('tier')},emph={emph:.2f})")
        elif key == "high" and row.get("tier") == "quiet":
            problems.append(
                f"shot-{i + 1:03d}:energy_high_quiet")
        elif key in ("quiet", "intro") and (
                row.get("tier") == "hot" and emph > 0.85):
            problems.append(
                f"shot-{i + 1:03d}:energy_{key}_overheated"
                f"(emph={emph:.2f})")
        elif key == "outro" and row.get("tier") != "hot":
            problems.append(
                f"shot-{i + 1:03d}:finale_not_hot"
                f"(tier={row.get('tier')})")
    pairs = [(c.get("energy_at", c.get("energy")),
              _shot_intensity(r))
             for r, c in zip(rows, ctxs)]
    energies = [a for a, _ in pairs if _is_number(a)]
    if len(energies) >= 4 and max(energies) - min(energies) > 0.1:
        corr = pearson_corr(pairs)
        if corr is not None and corr < 0:
            problems.append(
                f"energy_intensity_corr_negative({corr})")
    return problems


def kill_order_reason_problems(result, n_shots,
                               strict_kill_index=True):
    """fix125: every kill in kill_order needs an AI-stated role
    (intro/build/drop/climax/outro) and reason, aligned with
    kill_order.  First=intro, last=outro, >=4 kills need a
    climax somewhere.  Program never invents a role/reason."""
    if not isinstance(result, dict):
        return ["kill_order_reasons"]
    rows = result.get("kill_order_reasons")
    if not isinstance(rows, list) or len(rows) < n_shots:
        got = len(rows) if isinstance(rows, list) else 0
        return [f"kill_order_reasons[{got}<{n_shots}]"]
    order = result.get("kill_order")
    order = order if isinstance(order, list) else []
    problems = []
    roles = []
    for i, row in enumerate(rows[:n_shots]):
        if not isinstance(row, dict):
            problems.append(f"kill_order_reasons[{i}]")
            roles.append(None)
            continue
        roles.append(row.get("role"))
        if row.get("role") not in VALID_KILL_ROLES:
            problems.append(f"kill_order_reasons[{i}].role")
        reason = row.get("reason")
        if not (isinstance(reason, str)
                and len(reason.strip()) >= 2):
            problems.append(f"kill_order_reasons[{i}].reason")
        # fix126: kill_index is a redundant copy of kill_order[i];
        # a mismatch is normalized from kill_order on output, so
        # the master gate (strict_kill_index=False) must not
        # reject an otherwise valid AI plan over it
        # (montage_22 died on this alone).  Role+reason aligned
        # by position remain AI-required.
        ki = row.get("kill_index")
        if strict_kill_index and ki is not None \
                and i < len(order) and (
                    isinstance(ki, bool)
                    or not isinstance(ki, (int, float))
                    or int(ki) != int(order[i])):
            problems.append(
                f"kill_order_reasons[{i}].kill_index")
    if n_shots >= 2 and roles and roles[0] in VALID_KILL_ROLES \
            and roles[0] != "intro":
        problems.append("kill_order_reasons[0].role!=intro")
    if n_shots >= 2 and roles and roles[-1] in VALID_KILL_ROLES \
            and roles[-1] != "outro":
        problems.append("kill_order_reasons[-1].role!=outro")
    if n_shots >= 4 and "climax" not in roles:
        problems.append("kill_order_reasons:no_climax")
    return problems


def _normalized_kill_order_reasons(result, order):
    rows = (result.get("kill_order_reasons")
            if isinstance(result, dict) else None)
    if not isinstance(rows, list):
        return []
    out = []
    for i, idx in enumerate(order or []):
        row = rows[i] if i < len(rows) else None
        if isinstance(row, dict):
            out.append({
                "kill_index": int(idx),
                "role": row.get("role"),
                "reason": str(row.get("reason") or "")[:200],
            })
    return out


def diversity_metrics(shots):
    """fix125 measured bias numbers (log + gates share these)."""
    rows = [r for r in (shots or []) if isinstance(r, dict)]
    tech_rows = [[t for t in (r.get("techniques") or [])
                  if t in TECHNIQUE_SYSTEMS] for r in rows]
    systems = [TECHNIQUE_SYSTEMS[t] for row in tech_rows
               for t in row]
    consecutive = {}
    for sys_name in set(systems):
        run = best = 0
        for row in tech_rows:
            if sys_name in {TECHNIQUE_SYSTEMS[t] for t in row}:
                run += 1
                best = max(best, run)
            else:
                run = 0
        consecutive[sys_name] = best
    # fix128: foundation (camera/color) and appearance systems
    # are reported separately; every classified system appears
    # (0 when unused) so logs show the whole split.
    foundation_consecutive = {
        s: consecutive.get(s, 0) for s in FOUNDATION_SYSTEMS}
    appearance_consecutive = {
        s: consecutive.get(s, 0) for s in APPEARANCE_SYSTEMS}
    # fix130: kill-effect diversity is measured on the
    # EFFECTIVE effects (technique-mapped, max 2/shot), with
    # declared kept beside it (montage_26: declared
    # zoom_punch 8/9 vs effective radial_blur 6/9).
    declared_ke = [_row_declared_kill_effect(r) for r in rows]
    effective_ke = [_row_effective_kill_effects(r)
                    for r in rows]
    ke = [KILL_EFFECT_SYSTEMS.get(eff)
          for effs in effective_ke for eff in effs]
    ke = [v for v in ke if v and v != "none"]
    # declared light ratio kept beside the effective one:
    # gates check both (effective = what renders, declared =
    # what the AI said; either light-heavy is named).
    _declared_ke_sys = [KILL_EFFECT_SYSTEMS.get(d)
                        for d in declared_ke]
    _declared_ke_sys = [v for v in _declared_ke_sys
                        if v and v != "none"]
    kill_camera = [_row_kill_camera_techniques(r)
                   for r in rows]
    kill_camera_families = [
        KILL_CAMERA_FAMILIES[t] for row in kill_camera
        for t in row]
    _primaries = []
    for r in rows:
        _ckm = _row_camera_kill_moment(r)
        _primaries.append(
            _ckm.get("primary_technique") if _ckm else
            (kill_camera[len(_primaries)][0]
             if kill_camera[len(_primaries)] else None))
    _hold = sum(1 for t in _primaries
                if t in KILL_CAMERA_HOLD_TECHNIQUES)
    _consec = _run = 0
    _prev_primary = None
    for t in _primaries:
        _run = _run + 1 if t and t == _prev_primary else 1
        _prev_primary = t
        _consec = max(_consec, _run if t else 0)
    fasts = [_finite(r.get("speed_ramp_fast"), 1.0) for r in rows
             if _is_number(r.get("speed_ramp_fast"))]
    slows = [_finite(r.get("speed_ramp_slow"), 1.0) for r in rows
             if _is_number(r.get("speed_ramp_slow"))]
    return {
        "shots": len(rows),
        "unique_systems": len(set(systems)),
        "system_consecutive_max": max(consecutive.values(),
                                      default=0),
        "system_consecutive": consecutive,
        "foundation_systems": list(FOUNDATION_SYSTEMS),
        "appearance_systems": list(APPEARANCE_SYSTEMS),
        "foundation_unique_systems": len(
            set(systems) & set(FOUNDATION_SYSTEMS)),
        "appearance_unique_systems": len(
            set(systems) & set(APPEARANCE_SYSTEMS)),
        "foundation_system_consecutive": foundation_consecutive,
        "appearance_system_consecutive": appearance_consecutive,
        "foundation_consecutive_max": max(
            foundation_consecutive.values(), default=0),
        "appearance_consecutive_max": max(
            appearance_consecutive.values(), default=0),
        "light_ratio": (round(ke.count("light") / len(ke), 3)
                        if ke else None),
        "effective_light_ratio": (
            round(ke.count("light") / len(ke), 3)
            if ke else None),
        "declared_light_ratio": (
            round(_declared_ke_sys.count("light")
                  / len(_declared_ke_sys), 3)
            if _declared_ke_sys else None),
        "cam_orbit_sweep_ratio": (
            round(sum(1 for row in tech_rows
                      if "cam_orbit_sweep" in row)
                  / len(rows), 3) if rows else None),
        # kill_effect_unique is the EFFECTIVE count (fix130);
        # declared is reported separately, never scored.
        # fix149: "none" is not a kind.  Counting it made an
        # all-none plan read kill_effect_unique=1 in metrics /
        # projected shortfall while the hard gate read 0, so
        # the deadline was invisible until the final gate.
        "kill_effect_unique": len(
            {eff for effs in effective_ke for eff in effs
             if eff and eff != "none"}),
        "effective_kill_effect_unique": len(
            {eff for effs in effective_ke for eff in effs
             if eff and eff != "none"}),
        "declared_kill_effect_unique": len(
            {d for d in declared_ke if d and d != "none"}),
        "declared_kill_effects": declared_ke,
        "effective_kill_effects": effective_ke,
        "kill_camera_techniques": kill_camera,
        "kill_camera_technique_unique": len(
            {t for row in kill_camera for t in row}),
        "kill_camera_family_unique": len(
            set(kill_camera_families)),
        "kill_camera_families": sorted(
            set(kill_camera_families)),
        # DeepSeek fix130 diversity (effective values)
        "unique_camera_techniques": len(
            {t for row in kill_camera for t in row}),
        "camera_hold_ratio": (
            round(_hold / len(rows), 3) if rows else None),
        "camera_consecutive_max": _consec,
        "camera_kill_moment_primaries": _primaries,
        "technique_usage_counts": technique_usage_counts(rows),
        "skillshot_color_unique": len(
            {r.get("skillshot_color") for r in rows
             if r.get("skillshot_color")}),
        "speed_fast_range": (round(max(fasts) - min(fasts), 3)
                             if fasts else None),
        "speed_slow_range": (round(max(slows) - min(slows), 3)
                             if slows else None),
        # fix127: are the new character/skill ids actually
        # being picked?  Measured only; no minimum is forced
        # (new-id minimum-1 is not mandatory, Aimin 2026-12-20)
        # and fx_mosaic_character has no count cap.
        "fix127_technique_count": sum(
            1 for row in tech_rows for t in row
            if t in FIX127_TECHNIQUES),
        "fix127_technique_unique": len(
            {t for row in tech_rows for t in row
             if t in FIX127_TECHNIQUES}),
        "mosaic_character_count": sum(
            1 for row in tech_rows
            if "fx_mosaic_character" in row),
    }


def system_diversity_problems(shots):
    """fix125 stricter bias gates (retry targets, never a
    program rewrite): unique_systems>=4,
    system_consecutive_max<=2, light_ratio<=0.5,
    cam_orbit_sweep_ratio<=0.3, no technique id on >50% of
    shots, kill_effect>=3 kinds / colour>=2 kinds, and real
    speed variation (all-fast within 1.0+-0.1 with range<=0.05,
    or an unvarying slow ramp, is flat).  <4 shots exempt."""
    rows = [r for r in (shots or []) if isinstance(r, dict)]
    # fix127: mutually cancelling pairs are wrong at any
    # plan size, so they gate even below the <4 exemption.
    conflicts = []
    for i, r in enumerate(rows):
        _raw = _row_techniques(r)
        _tech = {t for t in _raw if t in TECHNIQUE_SYSTEMS}
        for _a, _b in _technique_conflicts(_tech):
            conflicts.append(
                f"shot-{i + 1:03d}:technique_conflict:"
                f"{_a}+{_b}")
        # fix130 selection contract, named at any plan size
        for _t in _raw:
            if _t not in VALID_TECHNIQUES:
                conflicts.append(
                    f"shot-{i + 1:03d}:techniques_unknown:{_t}")
        if len(_raw) > 6:
            conflicts.append(
                f"shot-{i + 1:03d}:techniques_too_many:"
                f"{len(_raw)}>6")
        _ke_ids = [t for t in _raw
                   if t in TECHNIQUE_KILL_EFFECT]
        if len(_ke_ids) > 2:
            conflicts.append(
                f"shot-{i + 1:03d}:"
                "kill_effect_techniques_too_many:"
                + "+".join(_ke_ids))
    if len(rows) < 4:
        return conflicts
    m = diversity_metrics(rows)
    problems = list(conflicts)
    if m["unique_systems"] and m["unique_systems"] < 4:
        problems.append(
            f"unique_systems<4({m['unique_systems']})")
    for sys_name, run in sorted(
            m["system_consecutive"].items()):
        if run > DIVERSITY_LIMITS["system_consecutive_max"]:
            problems.append(
                f"system_consecutive_max>2:{sys_name}({run})")
    # light-heavy on EITHER basis is named: effective (what
    # renders, fix130) and declared (old gate meaning).
    _light_over = [
        (label, m[key]) for label, key in (
            ("effective", "effective_light_ratio"),
            ("declared", "declared_light_ratio"))
        if m.get(key) is not None
        and m[key] > DIVERSITY_LIMITS["light_ratio_max"]]
    if _light_over:
        problems.append(
            "light_ratio>0.5(" + ",".join(
                f"{label}={value:.2f}"
                for label, value in _light_over) + ")")
    if m["cam_orbit_sweep_ratio"] is not None \
            and m["cam_orbit_sweep_ratio"] > DIVERSITY_LIMITS[
                "cam_orbit_sweep_ratio_max"]:
        problems.append(
            "cam_orbit_sweep_ratio>0.3"
            f"({m['cam_orbit_sweep_ratio']:.2f})")
    counts = {}
    for r in rows:
        for tid in {t for t in (r.get("techniques") or [])
                    if t in TECHNIQUE_SYSTEMS}:
            counts[tid] = counts.get(tid, 0) + 1
    for tid, cnt in sorted(counts.items()):
        if cnt / len(rows) > DIVERSITY_LIMITS[
                "technique_id_ratio_max"]:
            problems.append(
                f"technique_id_dominant:{tid}"
                f"({cnt}/{len(rows)})")
    # fix152 conditional: all-none and 1-2 non-none shots
    # pass; >=3 non-none shots of one kind owe unique>=2
    # (matches the hard gate).
    if len(rows) >= 6 and m["kill_effect_unique"] == 1 \
            and _kill_effect_gate_state(rows)[1] >= 3:
        problems.append(
            f"kill_effect_unique<2({m['kill_effect_unique']})")
    # fix130 camera diversity gates apply only to plans that
    # carry camera_kill_moment data (real plans always do --
    # it is a required field); old plans/fixtures without the
    # data keep the pre-fix130 gates only.
    if _has_camera_kill_moment_data(rows):
        if len(rows) >= 6 \
                and m["unique_camera_techniques"] < 4:
            problems.append(
                "unique_camera_techniques<4"
                f"({m['unique_camera_techniques']})")
        if m["camera_hold_ratio"] is not None \
                and m["camera_hold_ratio"] > 0.4:
            problems.append(
                "camera_hold_ratio>0.4"
                f"({m['camera_hold_ratio']})")
        if m["camera_consecutive_max"] > 2:
            problems.append(
                "camera_consecutive_max>2"
                f"({m['camera_consecutive_max']})")
    if len(rows) >= 6 and m["skillshot_color_unique"] < 2:
        problems.append(
            "skillshot_color_unique<2"
            f"({m['skillshot_color_unique']})")
    fasts = [_finite(r.get("speed_ramp_fast"), 1.0) for r in rows
             if _is_number(r.get("speed_ramp_fast"))]
    if len(fasts) == len(rows) and fasts \
            and all(0.9 <= v <= 1.1 for v in fasts) \
            and max(fasts) - min(fasts) <= 0.05:
        problems.append(
            "speed_fast_variation_low"
            f"(range={max(fasts) - min(fasts):.2f},"
            f"all within 1.0+-0.1)")
    slows = [_finite(r.get("speed_ramp_slow"), 1.0) for r in rows
             if _is_number(r.get("speed_ramp_slow"))]
    if len(slows) == len(rows) and slows \
            and max(slows) - min(slows) <= 0.05:
        problems.append(
            "speed_slow_variation_low"
            f"(range={max(slows) - min(slows):.2f})")
    return problems


# fix128 (Aimin: completion-first best candidate): the per-shot
# diversity/energy check used to run only on attempt 0, so a
# correction answer was accepted unchecked and the assembled
# plan was WARN-only.  Now EVERY required-field-valid AI
# candidate inside the existing range(3) attempt budget is
# scored; a zero-violation candidate is accepted immediately,
# otherwise the least-violating AI candidate is kept.  The
# program only validates/selects among AI-produced candidates:
# it never invents, swaps or edits a field or technique id.
#
# Violation weights (score = sum(weight * units); raw_count =
# sum(units); shortfalls count one unit per missing kind):
#   technique_conflict 10 (cancelling pair on one shot)
#   energy_misalignment 8, cam_orbit_sweep_quota 8
#   technique_id_dominance 6, high_risk_technique_repeat2 6,
#   projected_unique_systems_shortfall 6/unit
#   appearance_system_3inrow 5, kill_effect_3inrow 5,
#   skillshot_color_3inrow 5, same_preset_effect 5,
#   viewpoint_same_as_prev 5,
#   projected_kill_effect_shortfall 5/unit,
#   projected_color_shortfall 5/unit
#   band_3inrow 4, single_system_repeat2 4,
#   light_ratio_projected 4,
#   projected_viewpoint_shortfall 4/unit,
#   projected_band_shortfall 4/unit
#   viewpoint_repeated 3/extra use, technique_id_repeat3 3,
#   projected_height_shortfall 3, speed_fast_flat 3,
#   speed_slow_flat 3
# Quotas/shortfalls are projected onto the FINAL shot count
# (cam_orbit_sweep >30%, technique id >50%, light >50%) or
# onto what the remaining slots can still add (unique
# systems/kill_effect kinds/colour kinds/viewpoint combos/
# bands), so an early shot is only charged when the target
# has become unreachable, and the final shot is charged the
# actual shortfall.  Plans of <4 shots keep the existing
# system_diversity_problems exemption for quota/shortfall
# terms (conflicts, energy, repeats still score).
# Tie-break is deterministic: lower score, then earlier
# attempt, then lower raw_count.
VIOLATION_WEIGHTS = {
    "technique_conflict": 10,
    "techniques_unknown": 10,
    "techniques_too_many": 10,
    "kill_effect_techniques_too_many": 10,
    "shake_intensity_invalid": 10,
    "projected_appearance_unique_shortfall": 5,
    "projected_kill_camera_shortfall": 5,
    "kill_camera_family_3inrow": 5,
    "camera_hold_ratio": 5,
    "camera_consecutive_max": 5,
    "energy_misalignment": 8,
    "cam_orbit_sweep_quota": 8,
    "technique_id_dominance": 6,
    "high_risk_technique_repeat2": 6,
    "projected_unique_systems_shortfall": 6,
    "appearance_system_3inrow": 5,
    "kill_effect_3inrow": 5,
    "skillshot_color_3inrow": 5,
    "same_preset_effect": 5,
    "viewpoint_same_as_prev": 5,
    "projected_kill_effect_shortfall": 5,
    "projected_color_shortfall": 5,
    "band_3inrow": 4,
    "single_system_repeat2": 4,
    "light_ratio_projected": 4,
    "projected_viewpoint_shortfall": 4,
    "projected_band_shortfall": 4,
    "viewpoint_repeated": 3,
    "technique_id_repeat3": 3,
    "projected_height_shortfall": 3,
    "speed_fast_flat": 3,
    "speed_slow_flat": 3,
    # fix130 composition layer (scored, never hard-stop)
    "emphasis_stacking": 4,
    "dominant_color_3inrow": 5,
    "dominant_color_mismatch": 3,
    "projected_dominant_color_shortfall": 4,
    "pitch_occupancy_mismatch": 3,
    "push_profile_out_of_range": 3,
}


def _technique_ids(row):
    if not isinstance(row, dict):
        return []
    return [t for t in (row.get("techniques") or [])
            if t in TECHNIQUE_SYSTEMS]


def _technique_systems_of(row):
    return {TECHNIQUE_SYSTEMS[t] for t in _technique_ids(row)}


# fix222 caps (BLOOM_CAP/FLASH_CAP/CINEMA_BAR_DEFAULT)
# moved to constants.py as the single source.
SEVERE_VIOLATION_KINDS = frozenset(
    k for k, w in VIOLATION_WEIGHTS.items() if w >= 8)

def severe_diversity_violations(names):
    return [n for n in (names or [])
            if str(n).split(":", 1)[0]
            in SEVERE_VIOLATION_KINDS]

def candidate_violation_score(prev_choices, cand,
                              total_shots=None, shot_index=None,
                              energy_context=None):
    """fix128 weighted violation score for one AI candidate.

    Pure measurement: neither prev_choices nor cand is mutated,
    and no replacement value is proposed here (the correction
    prompt names bans/quotas; the AI chooses replacements).
    fix130: kill-effect terms score the EFFECTIVE effects
    (declared light-heavy is named beside it).  "score"
    keeps its pre-fix130 meaning -- the violation score
    alone, 0 = no violation; the novelty bonus (unused
    system -4, unused id -2) lives in "ranking_score"
    (= score + novelty_bonus) and choose_best_candidate
    ranks violation first, then ranking_score, so novelty
    decides among equally-violating candidates but never
    beats a less-violating / zero-violation one
    (completion-first stays).
    Returns {"score", "violation_score", "ranking_score",
    "novelty_bonus",
    "raw_count", "violations", "violation_names",
    "declared_kill_effect", "effective_kill_effects", ...}.
    """
    prev = [r for r in (prev_choices or [])
            if isinstance(r, dict)]
    cand = cand if isinstance(cand, dict) else {}
    total = (int(total_shots)
             if _is_number(total_shots) and int(total_shots) > 0
             else len(prev) + 1)
    index = (int(shot_index) if _is_number(shot_index)
             else len(prev))
    remaining = max(0, total - index - 1)
    rows = prev + [cand]
    # camera diversity terms only when the AI actually
    # supplied kill-moment camera data (explicit ckm or a
    # named kill-camera technique); preset-derived compat
    # data alone keeps the old scoring.
    _camera_explicit = _has_camera_kill_moment_data(
        rows, explicit_only=True)
    violations = []

    def add(kind, detail="", units=1):
        violations.append({
            "name": kind + (f":{detail}" if detail else ""),
            "kind": kind,
            "weight": VIOLATION_WEIGHTS[kind],
            "units": int(units),
        })

    cand_tech = _technique_ids(cand)
    cand_sys = _technique_systems_of(cand)
    cand_effective = _row_effective_kill_effects(cand)
    for _a, _b in _technique_conflicts(cand_tech):
        add("technique_conflict", f"{_a}+{_b}")
    _raw_tech = _row_techniques(cand)
    for _t in _raw_tech:
        if _t not in VALID_TECHNIQUES:
            add("techniques_unknown", str(_t))
    if len(_raw_tech) > 6:
        add("techniques_too_many", f"{len(_raw_tech)}>6")
    _ke_ids = [t for t in _raw_tech
               if t in TECHNIQUE_KILL_EFFECT]
    if len(_ke_ids) > 2:
        add("kill_effect_techniques_too_many",
            "+".join(_ke_ids))
    if "shake_intensity" in cand and cand.get(
            "shake_intensity") not in VALID_SHAKE_INTENSITIES:
        add("shake_intensity_invalid",
            str(cand.get("shake_intensity")))
    if isinstance(energy_context, dict):
        for _p in energy_alignment_problems(
                [cand], [energy_context]):
            add("energy_misalignment", _p)
    if prev:
        last = prev[-1]
        _shared_eff = (set(cand_effective)
                       & set(_row_effective_kill_effects(last)))
        _declared_same = (
            _row_declared_kill_effect(cand)
            and _row_declared_kill_effect(cand)
            == _row_declared_kill_effect(last))
        if cand.get("camera_preset") \
                and cand.get("camera_preset") \
                == last.get("camera_preset") \
                and (_shared_eff or _declared_same):
            add("same_preset_effect",
                f"{cand.get('camera_preset')}/"
                f"{sorted(_shared_eff)[0] if _shared_eff else _row_declared_kill_effect(cand)}")
        _combo = tuple(cand.get("viewpoint_sequence") or [])
        if _combo:
            _combo_used = sum(
                1 for c in prev
                if tuple(c.get("viewpoint_sequence") or [])
                == _combo)
            if _combo == tuple(
                    last.get("viewpoint_sequence") or []):
                add("viewpoint_same_as_prev",
                    "->".join(_combo))
            if _combo_used >= 2:
                add("viewpoint_repeated",
                    f"{'->'.join(_combo)}x{_combo_used}",
                    units=_combo_used - 1)
        if (any(t in HIGH_RISK_TECHNIQUES for t in cand_tech)
                and any(t in HIGH_RISK_TECHNIQUES
                        for t in _technique_ids(last))):
            add("high_risk_technique_repeat2")
        _last_sys = _technique_systems_of(last)
        if len(cand_sys) == 1 and cand_sys == _last_sys:
            add("single_system_repeat2",
                next(iter(cand_sys)))
    if len(prev) >= 2:
        # kill effect 3 shots in a row on either basis
        # (effective = renders, declared = old meaning;
        # an effect repeating on both counts once)
        _eff3 = (set(cand_effective)
                 & set(_row_effective_kill_effects(prev[-1]))
                 & set(_row_effective_kill_effects(prev[-2])))
        _declared = _row_declared_kill_effect(cand)
        if _declared \
                and _row_declared_kill_effect(prev[-1]) \
                == _declared \
                and _row_declared_kill_effect(prev[-2]) \
                == _declared:
            _eff3 = _eff3 | {_declared}
        for _eff in sorted(_eff3):
            add("kill_effect_3inrow", _eff)
        _v = cand.get("skillshot_color")
        if _v and _v == prev[-1].get("skillshot_color") \
                == prev[-2].get("skillshot_color"):
            add("skillshot_color_3inrow", str(_v))
        # kill-moment camera family 3 in a row (shake-only
        # repetition included; hold/push/orbit/... all count)
        def _kc_families(row):
            return {KILL_CAMERA_FAMILIES[t]
                    for t in _row_kill_camera_techniques(row)
                    if t in KILL_CAMERA_FAMILIES}
        for _fam in sorted(_kc_families(cand)
                           & _kc_families(prev[-1])
                           & _kc_families(prev[-2])):
            # hold itself is never penalised (ratio cap only)
            if _camera_explicit and _fam != "hold":
                add("kill_camera_family_3inrow", _fam)
        def _primary(row):
            _ckm = _row_camera_kill_moment(row)
            if _ckm:
                return _ckm.get("primary_technique")
            _kc = _row_kill_camera_techniques(row)
            return _kc[0] if _kc else None
        _p = _primary(cand)
        if _camera_explicit and _p \
                and _p == _primary(prev[-1]) \
                == _primary(prev[-2]):
            add("camera_consecutive_max", f"{_p}x3")
        for _field in ("distance_band", "pitch_band"):
            _v = cand.get(_field)
            if _v and _v == prev[-1].get(_field) \
                    == prev[-2].get(_field):
                add("band_3inrow", f"{_field}={_v}")
        # appearance systems only: foundation (camera/color)
        # running 3-in-a-row is logged, never scored, so the
        # selection never forces dropping camera work.
        _app3 = (cand_sys & _technique_systems_of(prev[-1])
                 & _technique_systems_of(prev[-2])
                 & set(APPEARANCE_SYSTEMS))
        for _s in sorted(_app3):
            add("appearance_system_3inrow", _s)
        _id3 = (set(cand_tech)
                & set(_technique_ids(prev[-1]))
                & set(_technique_ids(prev[-2])))
        for _tid in sorted(_id3):
            add("technique_id_repeat3", _tid)
    if total >= 4:
        if "cam_orbit_sweep" in cand_tech:
            _ct = sum(1 for r in rows
                      if "cam_orbit_sweep"
                      in _technique_ids(r))
            if _ct / total > DIVERSITY_LIMITS[
                    "cam_orbit_sweep_ratio_max"]:
                add("cam_orbit_sweep_quota", f"{_ct}/{total}")
        _counts = {}
        for r in rows:
            for _tid in set(_technique_ids(r)):
                _counts[_tid] = _counts.get(_tid, 0) + 1
        for _tid in sorted(set(cand_tech)):
            if _counts.get(_tid, 0) / total > DIVERSITY_LIMITS[
                    "technique_id_ratio_max"]:
                add("technique_id_dominance",
                    f"{_tid}({_counts[_tid]}/{total})")
        _eff_all = [eff for r in rows
                    for eff in _row_effective_kill_effects(r)]
        _light = sum(1 for eff in _eff_all
                     if KILL_EFFECT_SYSTEMS.get(eff)
                     == "light")
        # projected: remaining shots add >=1 effective each.
        # Either basis light-heavy scores once: effective
        # (renders) and declared (old meaning, beside it).
        _denom = len(_eff_all) + remaining
        _eff_light_over = (
            any(KILL_EFFECT_SYSTEMS.get(eff) == "light"
                for eff in cand_effective) and _denom
            and _light / _denom > DIVERSITY_LIMITS[
                "light_ratio_max"])
        _declared_all = [_row_declared_kill_effect(r)
                         for r in rows]
        _declared_light = sum(
            1 for d in _declared_all
            if KILL_EFFECT_SYSTEMS.get(d) == "light")
        _declared_light_over = (
            KILL_EFFECT_SYSTEMS.get(
                _row_declared_kill_effect(cand)) == "light"
            and total
            and _declared_light / total > DIVERSITY_LIMITS[
                "light_ratio_max"])
        if _eff_light_over or _declared_light_over:
            add("light_ratio_projected",
                f"effective={_light}/{_denom},"
                f"declared={_declared_light}/{total}")

    if total >= 4 and _camera_explicit:
        _ckm = _row_camera_kill_moment(cand)
        _cand_primary = (_ckm.get("primary_technique")
                         if _ckm else None)
        if _cand_primary in KILL_CAMERA_HOLD_TECHNIQUES:
            _hold_ct = 0
            for r in rows:
                _r_ckm = _row_camera_kill_moment(r)
                _rp = (_r_ckm.get("primary_technique")
                       if _r_ckm else None)
                if _rp in KILL_CAMERA_HOLD_TECHNIQUES:
                    _hold_ct += 1
            if _hold_ct / total > 0.4:
                add("camera_hold_ratio",
                    f"{_hold_ct}/{total}>0.4")

    def _shortfall(kind, label, current, target, max_add):
        deficit = target - (current + max_add)
        if deficit > 0:
            add(kind,
                f"{label}={current}<{target}"
                f"(remaining={remaining})",
                units=deficit)

    _systems_union = set()
    for r in rows:
        _systems_union |= _technique_systems_of(r)
    if total >= 4:
        _unseen = len(set(TECHNIQUE_SYSTEMS.values())
                      - _systems_union)
        _shortfall(
            "projected_unique_systems_shortfall",
            "unique_systems", len(_systems_union),
            DIVERSITY_LIMITS["unique_systems_min"],
            min(_unseen, remaining * 6))
        _app_union = _systems_union & set(APPEARANCE_SYSTEMS)
        _shortfall(
            "projected_appearance_unique_shortfall",
            "appearance_unique_systems", len(_app_union), 4,
            min(len(set(APPEARANCE_SYSTEMS) - _app_union),
                remaining * 6))
        for _field in ("distance_band", "pitch_band"):
            _vals = {r.get(_field) for r in rows
                     if r.get(_field)}
            _shortfall("projected_band_shortfall", _field,
                       len(_vals), 2,
                       min(remaining, 3 - len(_vals)))
        _height = 1 if any(
            r.get("height_transition") not in (None, "none")
            for r in rows) else 0
        _shortfall("projected_height_shortfall",
                   "height_transition_non_none", _height, 1,
                   remaining)
    if total >= 6:
        # fix149: none is not a kind and one shot reliably
        # adds at most one new kind (montage_33: all-none
        # read unique=1 with remaining*2 headroom, so the
        # shortfall only appeared on the last shot).
        _ke = {eff for r in rows
               for eff in _row_effective_kill_effects(r)
               if eff and eff != "none"}
        if len(_ke) == 1 and _kill_effect_gate_state(
                rows)[1] >= 3:
            _shortfall(
                "projected_kill_effect_shortfall",
                "effective_kill_effect_unique", len(_ke), 2,
                min(remaining,
                    len(VALID_KILL_EFFECTS) - 1 - len(_ke)))
        if _camera_explicit:
            _kc_unique = {
                t for r in rows
                for t in _row_kill_camera_techniques(r)}
            _shortfall("projected_kill_camera_shortfall",
                       "unique_camera_techniques",
                       len(_kc_unique), 4,
                       min(remaining * 2,
                           len(KILL_CAMERA_TECHNIQUES)
                           - len(_kc_unique)))
        _col = {r.get("skillshot_color") for r in rows
                if r.get("skillshot_color")}
        _shortfall("projected_color_shortfall",
                   "skillshot_color_unique", len(_col), 2,
                   min(remaining,
                       len(VALID_SS_COLORS) - len(_col)))
        _combos = {tuple(r.get("viewpoint_sequence") or [])
                   for r in rows
                   if r.get("viewpoint_sequence")}
        _shortfall("projected_viewpoint_shortfall",
                   "viewpoint_combo_unique", len(_combos), 3,
                   remaining)
    if total >= 4 and remaining == 0:
        _fasts = [_finite(r.get("speed_ramp_fast"), 1.0)
                  for r in rows
                  if _is_number(r.get("speed_ramp_fast"))]
        if len(_fasts) == len(rows) and _fasts \
                and all(0.9 <= v <= 1.1 for v in _fasts) \
                and max(_fasts) - min(_fasts) <= 0.05:
            add("speed_fast_flat")
        _slows = [_finite(r.get("speed_ramp_slow"), 1.0)
                  for r in rows
                  if _is_number(r.get("speed_ramp_slow"))]
        if len(_slows) == len(rows) and _slows \
                and max(_slows) - min(_slows) <= 0.05:
            add("speed_slow_flat")
    # fix130 composition scoring.  Every term only fires on
    # fields the AI actually supplied (or the gate derived
    # from its own fields), so pre-composition rows keep
    # their exact old scores.
    _strong = emphasis_strong_systems(cand)
    _primary = cand.get("emphasis_primary")
    if _primary in VALID_EMPHASIS_PRIMARY:
        _others = [s for s in _strong if s != _primary]
        if len(_others) >= 2 or (
                _primary == "none" and len(_strong) >= 2):
            add("emphasis_stacking",
                f"primary={_primary},strong={_strong}")
    elif len(_strong) >= 3:
        add("emphasis_stacking", f"strong={_strong}")
    _dom = cand.get("dominant_color")
    if _dom in VALID_DOMINANT_COLORS:
        if len(prev) >= 2 and _dom == prev[-1].get(
                "dominant_color") == prev[-2].get(
                "dominant_color"):
            add("dominant_color_3inrow", str(_dom))
        if (_dom in VALID_SS_COLORS
                and cand.get("skillshot_color")
                in VALID_SS_COLORS
                and cand.get("skillshot_color") != _dom
                and not cand.get("dominant_color_derived")):
            add("dominant_color_mismatch",
                f"dominant={_dom},skillshot="
                f"{cand.get('skillshot_color')}")
        if total >= 6:
            _dom_all = {r.get("dominant_color") for r in rows
                        if r.get("dominant_color")
                        in VALID_DOMINANT_COLORS}
            # only score the colour plan when the rows carry
            # one; projected = remaining shots can still add
            if len(_dom_all) + remaining < 3:
                add("projected_dominant_color_shortfall",
                    f"dominant_color_unique="
                    f"{len(_dom_all)}<3"
                    f"(remaining={remaining})",
                    units=3 - len(_dom_all) - remaining)
    _occ = cand.get("subject_occupancy_target_pct")
    if (_is_number(_occ)
            and not cand.get("subject_occupancy_derived")
            and _is_number(cand.get("camera_pitch_deg"))):
        _coupled = pitch_from_occupancy(_occ)
        if _coupled and abs(
                float(cand["camera_pitch_deg"])
                - _coupled["pitch_deg"]) > 15.0:
            add("pitch_occupancy_mismatch",
                f"occupancy={_occ}%,pitch="
                f"{cand['camera_pitch_deg']},coupled="
                f"{_coupled['pitch_deg']}")
    _rate = cand.get("push_in_rate_pct_per_s")
    _pdur = cand.get("push_in_duration_s")
    _derived_fields = cand.get(
        "push_profile_derived_fields") or []
    _clamped_fields = cand.get(
        "push_profile_clamped_fields") or []
    if (_is_number(_rate) and float(_rate) > 0
            and "push_in_rate_pct_per_s"
            not in _derived_fields
            and ("push_in_rate_pct_per_s" in _clamped_fields
                 or not (PUSH_RATE_RANGE[0] <= float(_rate)
                         <= PUSH_RATE_RANGE[1]))):
        add("push_profile_out_of_range",
            f"rate={_rate}%/s")
    if (_is_number(_pdur)
            and "push_in_duration_s" not in _derived_fields
            and ("push_in_duration_s" in _clamped_fields
                 or not (PUSH_DURATION_RANGE[0]
                         <= float(_pdur)
                         <= PUSH_DURATION_RANGE[1]))):
        add("push_profile_out_of_range",
            f"duration={_pdur}s")
    _violation_score = sum(v["weight"] * v["units"]
                           for v in violations)
    # fix130 novelty bonus: unused system -4, unused id -2
    _prev_ids = {t for r in prev for t in _technique_ids(r)}
    _prev_sys = set()
    for r in prev:
        _prev_sys |= _technique_systems_of(r)
    _unused_ids = sorted(set(cand_tech) - _prev_ids)
    _unused_sys = sorted(cand_sys - _prev_sys)
    _novelty = -4 * len(_unused_sys) - 2 * len(_unused_ids)
    return {
        # score = violation score only (old meaning, 0 =
        # clean); ranking_score carries the novelty bonus.
        "score": _violation_score,
        "violation_score": _violation_score,
        "ranking_score": _violation_score + _novelty,
        "novelty_bonus": _novelty,
        "unused_technique_ids": _unused_ids,
        "unused_systems": _unused_sys,
        "declared_kill_effect":
            _row_declared_kill_effect(cand),
        "effective_kill_effects": list(cand_effective),
        "raw_count": sum(v["units"] for v in violations),
        "violations": violations,
        "violation_names": [v["name"] for v in violations],
    }


def choose_best_candidate(candidates):
    """fix128 deterministic selection among AI candidates.

    Lowest violation score wins; among equally-violating
    candidates the novelty bonus decides via ranking_score,
    then ties break to the earlier attempt, then to the
    lower raw violation count.  Returns the candidate
    record unchanged (selection metadata lives beside the AI
    row, never inside it), or None for an empty list."""
    cands = [c for c in (candidates or [])
             if isinstance(c, dict)]
    if not cands:
        return None
    # fix130: completion-first -- violation_score ranks
    # first so a novel-but-violating candidate never beats a
    # zero-violation one; novelty (ranking_score) decides
    # among equal violations.  Pre-fix130 records without
    # violation_score/ranking_score fall back to score
    # (+ novelty_bonus when present).
    def _ranking(c):
        if c.get("ranking_score") is not None:
            return _finite(c.get("ranking_score"), 0.0)
        return (_finite(c.get("score"), 0.0)
                + _finite(c.get("novelty_bonus"), 0.0))
    return min(cands, key=lambda c: (
        # fix153: fewer deadline problems wins first; a
        # deadline-clean candidate always beats a
        # deadline-carrying one (records without the
        # field default to 0, old ranking unchanged).
        int(_finite(c.get("deadline_problem_count"), 0)),
        _finite(c.get("violation_score", c.get("score")), 0.0),
        _ranking(c),
        int(_finite(c.get("attempt"), 0)),
        int(_finite(c.get("raw_count"), 0))))


def diversity_correction_hint(prev_choices, cand, score_info,
                              total_shots, shot_index):
    """fix128 concrete bans/quotas for the correction prompt.

    Names exactly what must not repeat (sweep quota, previous
    systems/technique ids, repeated preset/effect/colour/
    viewpoint/bands, remaining diversity needs) and leaves
    every replacement choice to the AI."""
    prev = [r for r in (prev_choices or [])
            if isinstance(r, dict)]
    cand = cand if isinstance(cand, dict) else {}
    total = int(total_shots) if _is_number(total_shots) \
        else len(prev) + 1
    index = int(shot_index) if _is_number(shot_index) \
        else len(prev)
    remaining = max(0, total - index - 1)
    rows = prev + [cand]
    kinds = {v.get("kind") for v in
             (score_info or {}).get("violations") or []}
    lines = []
    _sweep_prev = sum(1 for r in prev
                      if "cam_orbit_sweep"
                      in _technique_ids(r))
    _sweep_max = int(total * DIVERSITY_LIMITS[
        "cam_orbit_sweep_ratio_max"])
    if total >= 4 and ("cam_orbit_sweep_quota" in kinds
                       or _sweep_prev >= _sweep_max):
        lines.append(
            f"cam_orbit_sweepは使用禁止（全体{total}ショットの"
            f"3割上限={_sweep_max}回まで、既に{_sweep_prev}回"
            "使用）。別のcamera技法をあなたが選ぶこと")
    if prev:
        _last = prev[-1]
        lines.append(
            "前ショットのtechniques"
            f"{_technique_ids(_last)}（系統"
            f"{sorted(_technique_systems_of(_last))}）と同じ"
            "組み合わせは避け、appearance系統は別の系統を"
            "入れること（camera/colorのfoundation系統は"
            "継続してよい）")
        if "same_preset_effect" in kinds:
            # effective basis, with the declared phrasing
            # beside it when the declared effect is the
            # shared one (both statements then true).
            _declared = _row_declared_kill_effect(cand)
            _eff = _row_effective_kill_effects(cand)
            if _declared and (_declared in _eff
                              or _declared
                              == _row_declared_kill_effect(
                                  _last)):
                lines.append(
                    f"camera_preset={cand.get('camera_preset')}"
                    f"とkill_effect={_declared}の組み合わせは"
                    "前ショットと同じため禁止"
                    f"（有効kill_effect{_eff}基準）")
            else:
                lines.append(
                    f"camera_preset={cand.get('camera_preset')}と"
                    f"有効kill_effect{_eff}の"
                    "組み合わせは前ショットと同じため禁止"
                    f"（宣言kill_effect={_declared}）")
        _combo = list(cand.get("viewpoint_sequence") or [])
        if _combo and kinds & {"viewpoint_same_as_prev",
                               "viewpoint_repeated"}:
            _used = sum(
                1 for c in prev
                if list(c.get("viewpoint_sequence") or [])
                == _combo)
            lines.append(
                f"viewpoint_sequence={_combo}は禁止"
                f"（既に{_used}回使用）")
    if "kill_effect_3inrow" in kinds:
        # effective basis; declared phrasing beside it only
        # when the declared effect really is 3-in-a-row too.
        _declared = _row_declared_kill_effect(cand)
        _declared_3 = bool(
            _declared and len(prev) >= 2
            and _row_declared_kill_effect(prev[-1]) == _declared
            and _row_declared_kill_effect(prev[-2]) == _declared)
        lines.append(
            (f"kill_effect={_declared}は3連続になるため禁止。"
             if _declared_3 else "")
            + "有効kill_effect"
            f"{_row_effective_kill_effects(cand)}は3連続に"
            "なるため禁止、techniques側の変換idか宣言"
            "kill_effectを別の値にすること（宣言だけ変えても"
            "有効kill_effectは変わらない）")
    if "skillshot_color_3inrow" in kinds:
        lines.append(
            f"skillshot_color={cand.get('skillshot_color')}は"
            "3連続になるため禁止、別の値をあなたが選ぶこと")
    if "kill_camera_family_3inrow" in kinds:
        lines.append(
            "キル時カメラ技法の系統が3連続になるため、"
            "シェイク以外（cam_push_in_fast/cam_hold_still/"
            "cam_pull_back_slow/cam_orbit_reverse等）も含め"
            "別の系統をあなたが選ぶこと")
    if "band_3inrow" in kinds:
        for _field in ("distance_band", "pitch_band"):
            if len(prev) >= 2 and cand.get(_field) \
                    and cand.get(_field) \
                    == prev[-1].get(_field) \
                    == prev[-2].get(_field):
                lines.append(
                    f"{_field}={cand.get(_field)}は3連続に"
                    "なるため禁止")
    if "appearance_system_3inrow" in kinds and len(prev) >= 2:
        _app3 = sorted(
            _technique_systems_of(cand)
            & _technique_systems_of(prev[-1])
            & _technique_systems_of(prev[-2])
            & set(APPEARANCE_SYSTEMS))
        lines.append(
            f"appearance系統{_app3}は3連続になるため避け、"
            "別のappearance系統をあなたが選ぶこと")
    for _a, _b in _technique_conflicts(_technique_ids(cand)):
        lines.append(
            f"{_a}と{_b}は同じショットに入れないこと")
    _raw = _row_techniques(cand)
    _unknown = [t for t in _raw if t not in VALID_TECHNIQUES]
    if _unknown:
        lines.append(
            f"未知のtechnique id {_unknown}は使えない。"
            "カタログのidに置き換えること")
    if len(_raw) > 6:
        lines.append(
            f"techniquesは{len(_raw)}個で上限6個を超える。"
            "あなたが6個以下に絞ること")
    _ke_ids = [t for t in _raw if t in TECHNIQUE_KILL_EFFECT]
    if len(_ke_ids) > 2:
        lines.append(
            f"kill_effect変換id{_ke_ids}は最大2個まで。"
            "あなたが2個以下に落とすこと")
    if "shake_intensity_invalid" in kinds:
        lines.append(
            "shake_intensityはweak/medium/strongのどれか")
    _counts = {}
    for r in rows:
        for _tid in set(_technique_ids(r)):
            _counts[_tid] = _counts.get(_tid, 0) + 1
    for _tid in sorted(set(_technique_ids(cand))):
        if total >= 4 and _counts.get(_tid, 0) / total \
                > DIVERSITY_LIMITS["technique_id_ratio_max"]:
            lines.append(
                f"technique {_tid}は全体の半分を超える"
                f"（{_counts[_tid]}/{total}）ため禁止")
    # remaining diversity needs, by name
    _systems_union = set()
    for r in rows:
        _systems_union |= _technique_systems_of(r)
    _need_sys = DIVERSITY_LIMITS["unique_systems_min"] \
        - len(_systems_union)
    if total >= 4 and _need_sys > 0:
        _unused = sorted(set(TECHNIQUE_SYSTEMS.values())
                         - _systems_union)
        lines.append(
            f"残り{remaining}ショットでunique_systemsを"
            f"{len(_systems_union)}→"
            f"{DIVERSITY_LIMITS['unique_systems_min']}以上に"
            f"する必要があり、未使用系統{_unused}から"
            "あなたが選ぶこと")
    if total >= 6:
        _ke = sorted({eff for r in rows
                      for eff in _row_effective_kill_effects(r)
                      if eff and eff != "none"})
        if len(_ke) == 1 and _kill_effect_gate_state(
                rows)[1] >= 3:
            _declared_ke = sorted(
                {d for d in (_row_declared_kill_effect(r)
                             for r in rows)
                 if d and d != "none"})
            lines.append(
                f"有効kill_effectは現在{len(_ke)}種{_ke}"
                f"（kill_effectは現在{len(_declared_ke)}種"
                f"{_declared_ke}、宣言基準）、残り"
                f"{remaining}ショットで2種以上にすること"
                "（未使用の有効kill_effectになるtechnique id"
                "か宣言kill_effectをあなたが選ぶ）")
        _kc = sorted({t for r in rows
                      for t in _row_kill_camera_techniques(r)})
        if len(_kc) < 4:
            lines.append(
                f"キル時カメラ技法は現在{len(_kc)}種{_kc}、"
                "シェイクに閉じずcam_hold_still/cam_push_in_"
                "fast/cam_pull_back_slow等も含め"
                "unique_camera_techniques4種以上を目指すこと"
                "（hold比率は0.4以下、同じprimary3連続禁止）")
        _col = sorted({r.get("skillshot_color") for r in rows
                       if r.get("skillshot_color")})
        if len(_col) < 2:
            lines.append(
                f"skillshot_colorは現在{len(_col)}種{_col}、"
                f"残り{remaining}ショットで2種以上にする"
                "こと")
    if "emphasis_stacking" in kinds:
        lines.append(
            "強調単一原則違反: キル瞬間の強調は"
            f"emphasis_primary={cand.get('emphasis_primary')}"
            "の1系統に絞り、他の強い系統"
            f"{emphasis_strong_systems(cand)}は弱めること"
            "（shake/blur/glow/色転び/寄りの重ね掛け禁止、"
            "2つ目は弱強度のみ）")
    if "dominant_color_3inrow" in kinds:
        lines.append(
            f"dominant_color={cand.get('dominant_color')}は"
            "3連続になるため禁止、支配色プランの配分に沿って"
            "別の色をあなたが選ぶこと")
    if "dominant_color_mismatch" in kinds:
        lines.append(
            "dominant_colorとskillshot_colorを一致させること"
            "（ただし全体計画の配分色が優先。配分が"
            "mono/teal/whiteならdominant_colorは配分通りで"
            "skillshot_colorと違ってよい）"
            f"（現在 dominant={cand.get('dominant_color')}, "
            f"skillshot={cand.get('skillshot_color')}）")
    if "pitch_occupancy_mismatch" in kinds:
        lines.append(
            "占有率と俯角を連動させること（占有6%→pitch約55、"
            "18%→30、35%→20で25クランプ）。"
            f"現在占有={cand.get('subject_occupancy_target_pct')}%"
            f" pitch={cand.get('camera_pitch_deg')}")
    if "push_profile_out_of_range" in kinds:
        lines.append(
            "寄りプロファイルは+20-35%/s・1-2.5s・加速カーブ・"
            "寄ったら引く、の範囲であなたが選び直すこと")
    if "energy_misalignment" in kinds:
        lines.append(
            "エネルギー整合不足: section_key/energy_atに"
            "合わせてtier/skillshot_emphasis/距離をあなたが"
            "変えること")
    if lines:
        lines.append(
            "代替の選択はすべてあなた（AI）が決めること。"
            "プログラムは差し替えない")
    return "。".join(lines)


def _sanitized_diversity_selection(value):
    """fix128 additive direction-JSON metadata, defensively
    copied (absent/garbled cached values become None)."""
    if not isinstance(value, list):
        return None
    out = []
    for row in value:
        if not isinstance(row, dict):
            continue
        out.append({
            "shot_id": str(row.get("shot_id") or ""),
            "shot_index": int(_finite(
                row.get("shot_index"), 0)),
            "candidates": int(_finite(
                row.get("candidates"), 0)),
            "chosen_attempt": int(_finite(
                row.get("chosen_attempt"), 0)),
            "score": _finite(row.get("score"), 0.0),
            "raw_count": int(_finite(
                row.get("raw_count"), 0)),
            "mode": str(row.get("mode") or ""),
            "violations": [str(v) for v in
                           (row.get("violations") or [])
                           if isinstance(v, str)],
            "violation_score": _finite(
                row.get("violation_score",
                        row.get("score")), 0.0),
            "novelty_bonus": _finite(
                row.get("novelty_bonus"), 0.0),
            "ranking_score": _finite(
                row.get("ranking_score"),
                _finite(row.get("score"), 0.0)
                + _finite(row.get("novelty_bonus"), 0.0)),
            "declared_kill_effect":
                row.get("declared_kill_effect"),
            "effective_kill_effects": [
                str(v) for v in
                (row.get("effective_kill_effects") or [])
                if isinstance(v, str)],
        })
    return out or None


# fix136 P1 (DeepSeek diagnosis): prompt budgets.  Shot
# prompts reached ~15.3k chars (~7.4k est. tokens) against
# num_ctx=16384 -- inside the window, but far past what a
# 4B follows reliably with ~30 simultaneous gates.  Budget:
# shot <=5000 est. tokens, global <=4000.  Estimate is
# JP-aware (non-ASCII ~1 token/char, ASCII ~1/4); Ollama
# prompt_eval_count is the ground truth when available.
PROMPT_BUDGET_TOKENS = {"global": 4000, "shot": 5000}


def estimate_tokens(text):
    text = text or ""
    non_ascii = sum(1 for c in text if ord(c) > 127)
    return int(non_ascii + (len(text) - non_ascii) / 4)


def prompt_stats(prompt):
    """fix125: prompt size for the [AI-PROMPT] timing log."""
    text = prompt or ""
    return {"chars": len(text),
            "est_tokens": estimate_tokens(text),
            "lines": text.count("\n") + 1 if text else 0}


def prompt_budget_note(phase, prompt):
    budget = PROMPT_BUDGET_TOKENS.get(
        "global" if phase == "global" else "shot")
    est = estimate_tokens(prompt)
    return (f"[PROMPT_BUDGET] phase={phase} "
            f"est_tokens={est} budget={budget} "
            f"over={est > budget} num_ctx=16384")


def music_change_verification_steps():
    """fix125 manual verification when the song changes.

    1. Fix one replay + kill set; prepare two songs whose BPM,
       energy curve and climax position clearly differ.
    2. For each song, build_global_prompt + build_shot_prompt
       for every shot (no Ollama needed): confirm section_key,
       energy_at, energy_trend and climax_distance_beats in
       each per-shot prompt differ between the songs and track
       the new climax (sign flips around it).
    3. Run the full AI plan per song (cache cleared / different
       music): kill_order_reasons roles must move with the
       climax (climax role on the kill nearest the new climax),
       not copy the other song's roles.
    4. Check the log: [AI-PROMPT] chars/elapsed per phase,
       [DIVERSITY] metrics (unique_systems>=4,
       system_consecutive_max<=2, light_ratio<=0.5,
       cam_orbit_sweep_ratio<=0.3), [ENERGY-ARC]
       corr(energy,intensity) >= 0, speed_fast/slow ranges
       > 0.05.  Any shortfall must appear as a named retry or
       WARN, never a silent program rewrite.
    5. Watch both videos: climax shot is hot/close/emphasis
       high, quiet/intro shots are wide/calm, finale is hot;
       camera offset stays 8.3ms (unchanged by fix125)."""
    return [
        "same kills, two songs with different BPM/energy/climax",
        "per-shot prompts: section_key/energy_at/energy_trend/"
        "climax_distance_beats differ and track the new climax",
        "kill_order_reasons climax role moves to the kill "
        "nearest the new climax",
        "log: [AI-PROMPT] chars+elapsed, [DIVERSITY] metrics "
        "within limits, corr(energy,intensity)>=0, speed "
        "ranges>0.05, shortfalls named retry/WARN",
        "watch: climax hot/close, quiet wide/calm, finale hot; "
        "camera offset still 8.3ms",
    ]


def diversity_problems(shots):
    """fix116 diversity gates over the assembled AI plan.

    Returns named problems; caller correction-retries the last
    shot once, then stops (never program-rewrites a choice).
    Small plans (<4 shots) are exempt from variety minimums."""
    rows = [r for r in (shots or []) if isinstance(r, dict)]
    problems = []
    if len(rows) < 4:
        return problems
    if len({r.get("distance_band") for r in rows}) < 2:
        problems.append("distance_band_unique<2")
    if len({r.get("pitch_band") for r in rows}) < 2:
        problems.append("pitch_band_unique<2")
    if all(r.get("height_transition") == "none" for r in rows):
        problems.append("height_transition_all_none")
    # fix218 variety: re-question target only; the caller
    # WARN-accepts the AI judgment (never program-swapped).
    for _f218 in ("transition_mask", "zoom_type",
                  "zoom_endpoint_timing",
                  "merihari_profile"):
        _vals218 = [r.get(_f218) for r in rows
                    if r.get(_f218)]
        if len(_vals218) == len(rows) \
                and len(set(_vals218)) < 2:
            problems.append(
                f"{_f218}_diversity_deadline:"
                f"unique=1<2 all={_vals218[0]}")
    combos = {"->".join(r.get("viewpoint_sequence") or [])
              for r in rows}
    if len(rows) >= 6 and len(combos) < 3:
        problems.append("viewpoint_combo_unique<3")
    for field in ("distance_band", "pitch_band"):
        for i in range(2, len(rows)):
            v = rows[i].get(field)
            if v and v == rows[i - 1].get(field) \
                    == rows[i - 2].get(field):
                problems.append(f"{field}_repeat3")
                break
    # fix119 system diversity gates (montage_15: kill effects
    # were bright-family only).  Caller retries once, then
    # stops; program never rewrites an AI choice.
    _tech_rows = [[t for t in (r.get("techniques") or [])
                   if t in TECHNIQUE_SYSTEMS] for r in rows]
    _systems = [TECHNIQUE_SYSTEMS[t] for row in _tech_rows
                for t in row]
    if _systems and len(set(_systems)) < 4:
        problems.append(
            f"technique_system_unique<4({len(set(_systems))})")
    for i in range(1, len(_tech_rows)):
        _prev = {TECHNIQUE_SYSTEMS[t] for t in _tech_rows[i - 1]}
        _cur = {TECHNIQUE_SYSTEMS[t] for t in _tech_rows[i]}
        # same single system dominating two shots in a row
        if len(_prev) == 1 and _prev == _cur:
            problems.append(
                f"technique_system_repeat2:{next(iter(_cur))}")
            break
    for i in range(2, len(_tech_rows)):
        _common = (set(_tech_rows[i]) & set(_tech_rows[i - 1])
                   & set(_tech_rows[i - 2]))
        if _common:
            problems.append(
                f"technique_id_repeat3:{sorted(_common)[0]}")
            break
    for i in range(1, len(_tech_rows)):
        if (any(t in HIGH_RISK_TECHNIQUES
                for t in _tech_rows[i])
                and any(t in HIGH_RISK_TECHNIQUES
                        for t in _tech_rows[i - 1])):
            problems.append("high_risk_technique_repeat2")
            break
    _ke_systems = [KILL_EFFECT_SYSTEMS.get(eff)
                   for r in rows
                   for eff in _row_effective_kill_effects(r)]
    _ke_systems = [v for v in _ke_systems if v and v != "none"]
    if _ke_systems:
        _light_ratio = (_ke_systems.count("light")
                        / len(_ke_systems))
        if (_light_ratio > 0.5
                and len(set(_ke_systems)) < 3):
            problems.append(
                f"kill_effect_light_heavy({_light_ratio:.2f})")
    return problems


def eligible_kill_effects(neg_profile=None, used=None):
    """fix149 dictionary: kill_effect values the AI may pick
    under its own neg declaration, minus already-used kinds.
    neg_no_flash bans flash/bloom_burst/monochrome_flash;
    every other non-none value stays available (11 kinds),
    so kill_effect_unique>=3 is always satisfiable."""
    neg = set(neg_profile or [])
    used = set(used or [])
    out = []
    for eff in VALID_KILL_EFFECTS:
        if eff == "none" or eff in used:
            continue
        if "neg_no_flash" in neg and \
                eff in _NEG_FLASH_KILL_EFFECTS:
            continue
        out.append(eff)
    return out


def _kill_effect_technique_ids(effects, neg_profile=None):
    """Technique ids that render each kill_effect (dictionary
    for the correction prompt; the AI chooses)."""
    banned = neg_banned_techniques(neg_profile or []) \
        | PRESENTATION_EXCLUDED_TECHNIQUES
    out = {}
    for tid, eff in TECHNIQUE_KILL_EFFECT.items():
        if eff in (effects or []) and tid not in banned:
            out.setdefault(eff, []).append(tid)
    return out


# fix149 viewpoint combo dictionary (preset names verified in
# camera_presets.CAMERA_PRESETS): examples only, AI chooses.
VIEWPOINT_COMBO_EXAMPLES = (
    ("orbit_right", "orbit_left"), ("orbit_left", "push_in"),
    ("pull_back", "push_in"), ("wide_establish", "orbit_right"),
    ("high_crane", "push_in"), ("low_hero", "orbit_left"),
    ("close_quarter", "pull_back"), ("push_in", "pull_back"),
    ("wide_establish", "push_in"), ("orbit_right", "push_in"),
)


def _row_combo(row):
    return "->".join(row.get("viewpoint_sequence") or [])


def _row_effect_kinds(row):
    return {e for e in _row_effective_kill_effects(row)
            if e and e != "none"}


def _kill_effect_gate_state(rows):
    """fix152 (DeepSeek round2, option b): kill_effect
    diversity is owed only once effects are actually used
    on >=3 shots.  0-2 non-none shots pass (all-none is a
    legitimate janetto-style choice; 1-2 shots of one kind
    is a soft note, not a stopper).  >=3 non-none shots of
    a single kind still owe a second kind."""
    kinds = set()
    non_none = 0
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        k = _row_effect_kinds(r)
        if k:
            non_none += 1
            kinds |= k
    return kinds, non_none


def diversity_soft_notes(rows):
    """fix152: [DIVERSITY-SOFT] notes that never stop
    completion (AI judgment accepted, Aimin: all AI)."""
    kinds, non_none = _kill_effect_gate_state(rows)
    if len(kinds) == 1 and 1 <= non_none <= 2:
        return [
            "[DIVERSITY-SOFT] kill_effect single kind "
            f"{sorted(kinds)} on {non_none} non-none shot(s) "
            "(<3: pass, AI judgment; >=3 would owe "
            "unique>=2)"]
    return []


CAMERA_PRESET_NAMES = (
    "orbit_left", "orbit_right", "push_in", "pull_back",
    "low_hero", "high_crane", "close_quarter",
    "wide_establish")


def _row_is_slow(row):
    """fix149 slow shot: deep slow ramp or spd_slow_kill."""
    if "spd_slow_kill" in _row_techniques(row):
        return True
    slow = row.get("speed_ramp_slow")
    if slow is None:
        slow = row.get("ai_speed_slow")
    return _is_number(slow) and float(slow) <= 0.65


def _slow_target(n):
    return max(1, round(0.3 * n)) if n >= 4 else 0


def _preset_cap(n):
    return (n + 1) // 2 if n >= 4 else n


def _skillshot_color_applies(rows, skillshot_count=None):
    """fix149 guard: with 0-1 skillshot kills there is no
    skillshot colour diversity to demand (empty set unique=0
    must not fire).  Explicit count wins; otherwise infer
    from row flags when present, else apply (old plans)."""
    if skillshot_count is not None:
        return int(skillshot_count) >= 2
    if any("skillshot" in r for r in rows):
        return sum(1 for r in rows
                   if r.get("skillshot")) >= 2
    return True


# fix153: deadline/monotony problems are NOT structural
# invalidity.  montage_33 burned attempts 2-4 on shots
# 007-010 (226s) because deadline problems kept the
# candidate out of _candidates, then CAMERA-GATE re-asked
# the same dimensions (133s) and WARN-accepted anyway.
# Aimin: all presentation is AI judgment, monotony alone
# must not stop completion.  Deadline-only candidates are
# eligible (best-of-2 cap); attempts >=2 are spent only
# when a structural problem (missing/unknown/fx_min/
# colour-plan/neg/bands) remains.
_DEADLINE_DIMENSION_MARKS = (
    ("kill_effect", ("kill_effect_diversity_deadline",
                     "kill_effect_unique")),
    ("viewpoint_combo", ("viewpoint_combo_diversity_deadline",
                         "viewpoint_combo_consecutive",
                         "viewpoint_combo_unique")),
    ("skillshot_color", ("skillshot_color_diversity_deadline",
                         "skillshot_color_unique")),
    ("slow", ("slow_usage_deadline", "slow_usage=")),
    ("camera_preset", ("camera_preset_concentration",
                       "camera_preset_max")),
    ("transition_mask", ("transition_mask_diversity_deadline",)),
    ("zoom_type", ("zoom_type_diversity_deadline",)),
    ("zoom_endpoint_timing",
     ("zoom_endpoint_timing_diversity_deadline",)),
    ("merihari_profile",
     ("merihari_profile_diversity_deadline",)),
)


def diversity_problem_dimensions(problems):
    """fix153: diversity dimensions named by deadline or
    assembled-gate problems (for gate re-question dedup)."""
    dims = set()
    for prob in problems or []:
        text = str(prob)
        for dim, marks in _DEADLINE_DIMENSION_MARKS:
            if any(m in text for m in marks):
                dims.add(dim)
    return dims


def is_deadline_problem(problem):
    """fix153: True for diversity-deadline/monotony
    problems only (never structural invalidity)."""
    return bool(diversity_problem_dimensions([problem])) \
        and any(m in str(problem) for m in (
            "diversity_deadline", "slow_usage_deadline",
            "camera_preset_concentration",
            "viewpoint_combo_consecutive"))


def split_deadline_problems(problems):
    """fix153: (structural, deadline) split of shot
    problems.  Structural = everything that is not a
    diversity deadline (missing/unknown/fx_min/colour/
    neg/bands/inference)."""
    structural, deadline = [], []
    for prob in problems or []:
        (deadline if is_deadline_problem(prob)
         else structural).append(prob)
    return structural, deadline


# fix224 (Aimin: 演出の合格不合格判定はいらない。止まるのは
# 実行できない時だけ): validation problems split into
# (a) hard = execution impossible (missing/type/range that
# breaks filming/render), (b) presentation pass/fail
# (diversity/monotony/tier/lut/fx_min/colour-plan taste),
# (c) contradictory but executable (neg/technique conflict,
# zoom endpoint vs timing, camera_kill_moment secondary).
# (b)+(c) WARN-accept immediately (0 re-questions, within
# the max-1 cap); montage_57 burned attempt1-10 re-asking
# exactly these, incl. past checkpointed shots that a
# current-shot retry can never change (orbit_left x9).
_WARN_PROBLEM_MARKS224 = (
    "neg_conflict", "technique_conflict", "diversity",
    "deadline", "concentration", "repeat3", "fx_min",
    "dominant_color_plan_mismatch", "dominant_color",
    "emphasis_primary", ":tier", ":lut",
    "skillshot_color", "skillshot_timing", "beat_effect",
    "transition_in", "motion_blur", "height_transition",
    "shake_intensity", "zoom_endpoint_offset_s",
    "camera_kill_moment.secondary_technique",
    "camera_kill_moment.intensity",
    "camera_kill_moment.timing",
    "camera_kill_moment.hold_shake_conflict",
    "transition_mask_seconds<", "transition_mask_strength<",
    "merihari_push_seconds>", "merihari_push_seconds<",
    "merihari_hold_before_s", "merihari_pull_seconds=0",
    "zoom_techniques_too_many", "zoom_technique_conflict",
    "techniques_too_many", "kill_effect_techniques_too_many",
    "techniques_unknown", "techniques_excluded",
    "neg_unknown", "neg_too_many", "neg_no_rapid_cut",
    "distance_band", "pitch_band", "kill_effect",
    "camera_mode",
    # fix237 (montage_59 attempt1, 1223.7s): camera_track_
    # target was warn here, so shot-002 was WARN-accepted
    # without it and filming hard-stopped in replay_film
    # (ai_camera_track_target required, no dropped-flag
    # escape).  Filming-execution fields are hard at the
    # AI stage: re-ask that shot only, never warn-accept
    # into a filming failure.  See
    # EXECUTION_REQUIRED_FIELDS237 below.
    # fix232 (montage_58): executable presentation fields.
    # effect_enhance_* only copies when numeric (absent =
    # no enhancement), capture_passes absent/invalid =
    # base pass only (derived from the AI preset+bands by
    # reconcile; invalid rows are not copied at apply),
    # transition_mask absent/None = no mask.  None of
    # these can make filming/render impossible, so a
    # missing one must not burn a 35-58s re-question and
    # then die on a later JSON parse failure.
    "effect_enhance_strength",
    "effect_enhance_window_before",
    "effect_enhance_window_after",
    "capture_passes", "transition_mask",
    # fix233 (montage_58 shot-006): executable without
    # these fields.  viewpoint_sequence derives from
    # the AI preset (reconcile) or the preset executes
    # alone; camera_keyframes/camera_segments invalid
    # drops only the free/sequence declaration and the
    # AI camera_preset executes; zoom/merihari (and
    # transition_mask above) incomplete drops the whole
    # envelope/mask at apply (flagged), never a program
    # default.  camera_preset itself stays hard, as do
    # push_in_* (fix232) and target_focus.
    "viewpoint_sequence", "camera_keyframes",
    "camera_segments",
    "zoom_type", "zoom_endpoint_timing", "zoom_peak_pct",
    "merihari_profile", "merihari_push_seconds",
    "merihari_hold_after_s", "merihari_pull_seconds",
    "merihari_strength",
    # fix234 (montage_58 shot-010): present-but-out-of-
    # range occupancy is executable (apply clamps to
    # OCCUPANCY_RANGE and records it); a fraction like
    # 0.57 is normalised to percent in validation.
    # Only a wholly absent, underivable occupancy (no
    # colon suffix) stays hard.
    "subject_occupancy_target_pct:",
    # fix235 (montage_58 delay investigation): numeric /
    # vocabulary / missing presentation fields are warn,
    # not attempt-stopping hard.  Apply copies each only
    # when numeric/valid (absent = that effect absent,
    # never a program default) and records dropped ones
    # in ai_presentation_dropped_incomplete so the render
    # ai_required gate passes flagged fields only.
    # Camera geometry absent = the AI preset geometry
    # executes.  Hard stays: shots/not_dict,
    # camera_preset, target_focus(+fallback),
    # push_in_* (existing test classification),
    # occupancy absent+underivable.
    "camera_distance_mult", "camera_yaw_offset_deg",
    "camera_base_yaw_deg", "camera_pitch_deg",
    "punch_strength", "speed_ramp_slow",
    "speed_ramp_fast", "skillshot_emphasis",
    "saturation", "contrast", "bloom_opacity",
    ":shake", "flash_brightness", "cinema_bar_fraction",
    "transition_mask_seconds", "transition_mask_strength",
    "camera_kill_moment", ":techniques",
)


def _problem_shot_number(text):
    """fix232: shot number a problem names, or None."""
    m = re.search(r"shot-(\d+)", str(text))
    return int(m.group(1)) if m else None


def relabel_shot_problems(problems, current_shot):
    """fix232: single-candidate validation
    (missing_required_ai_fields({"shots": [cand]}, 1))
    numbers its only row shot-001 whatever shot is
    actually being asked, so montage_58 shot-002's own
    missing fields logged as shot-001:* and read as a
    past shot's problems.  Rewrite the label to the
    shot really being validated; field names unchanged,
    so hard/warn classification sees the truth."""
    out = []
    for prob in problems or []:
        text = str(prob)
        if _problem_shot_number(text) is not None:
            text = re.sub(
                r"shot-\d+",
                f"shot-{int(current_shot):03d}", text,
                count=1)
        out.append(text)
    return out


def _correction_value_hints(problems):
    """fix233: concrete valid values for the named fields
    only.  montage_58 shot-006 was re-asked for
    push_in_curve:ease_in without the correction ever
    listing the accepted values, inside a 6069-token
    prompt (budget 5000) that then degraded the answer.
    A dictionary, not an assignment: the AI still picks."""
    text = " ".join(str(x) for x in (problems or []))
    hints = []
    def _has(*marks):
        return any(m in text for m in marks)
    if _has("push_in_curve"):
        hints.append(
            "push_in_curveはaccelerate|ease_in|ease_out|"
            "ease_in_out|smoothstep|linearのどれか1つ"
            "（ease_in=後半加速）")
    if _has("push_in_rate_pct_per_s"):
        hints.append(
            "push_in_rate_pct_per_sは数値（寄るなら20-35、"
            "寄らないなら0）")
    if _has("push_in_duration_s"):
        hints.append("push_in_duration_sは1-2.5の数値")
    if _has("pull_back_after_push"):
        hints.append("pull_back_after_pushはtrue/false")
    if _has("camera_preset"):
        hints.append(
            "camera_presetは出力形式のcamera_preset候補から"
            "正確に1つ（必須。省略不可）")
    if _has("camera_track_target"):
        hints.append(
            "camera_track_targetはprotagonist|victim|"
            "midpointのどれか1つ（必須。省略不可、"
            "無いと撮影できない）")
    if _has("viewpoint_sequence"):
        hints.append(
            "viewpoint_sequenceはpreset名1-3個のリスト")
    if _has("camera_keyframes"):
        hints.append(
            "camera_keyframesはcamera_mode=free時のみ2-8件"
            "（beat_offset/yaw/pitch/dist/easing、easingは"
            "linear|ease_in|ease_out|ease_in_out|smoothstep）。"
            "freeでないならcamera_mode=presetにすること")
    if _has("camera_segments"):
        hints.append(
            "camera_segmentsはcamera_mode=preset_sequence時のみ"
            "1-4件（beat_start<beat_end/preset/easing）。"
            "使わないならcamera_mode=presetにすること")
    if _has("zoom_type"):
        hints.append("zoom_typeは" + "|".join(VALID_ZOOM_TYPES))
    if _has("zoom_endpoint_timing"):
        hints.append(
            "zoom_endpoint_timingは"
            + "|".join(VALID_ZOOM_ENDPOINT_TIMINGS)
            + "、zoom_endpoint_offset_sは-1.5-1.5")
    if _has("zoom_peak_pct"):
        hints.append("zoom_peak_pctは0-30の数値")
    if _has("merihari"):
        hints.append(
            "merihari_profileは"
            + "|".join(VALID_MERIHARI_PROFILES)
            + "、hold_before_s0-2/push_seconds0.10-2.5/"
            "hold_after_s0-2/pull_seconds0-2.5/strength0-1")
    if _has("transition_mask"):
        hints.append(
            "transition_maskは" + "|".join(VALID_TRANSITION_MASKS)
            + "、seconds0-0.60/strength0-1"
            "（noneなら両方0）")
    if _has("capture_passes"):
        hints.append(
            "capture_passesは1-3件（preset/distance_band="
            "close|mid|far/pitch_band=low|mid|high）")
    if _has("effect_enhance"):
        hints.append(
            "effect_enhance_strength0-1/"
            "window_before0.05-0.40/window_after0.10-0.60")
    if _has("target_focus"):
        hints.append(
            "target_focusは{killer,victim}数値で合計>0、"
            "target_focus_fallbackはkiller_only|victim_only|"
            "raiseの値か優先順位リスト")
    if _has("distance_band"):
        hints.append(
            "distance_bandはclose|mid|far、"
            "camera_distance_multはclose0.75-1.0/mid1.0-1.2/"
            "far1.2-1.35に合わせる")
    if _has("pitch_band"):
        hints.append(
            "pitch_bandはlow|mid|high、camera_pitch_degは"
            "low25-35/mid35-50/high50-65に合わせる")
    if _has("camera_kill_moment", "shake_intensity"):
        hints.append(
            "camera_kill_momentはprimary_technique/"
            "secondary_technique/intensity=weak|medium|strong/"
            "timing=before|at|after、shake_intensityも"
            "weak|medium|strong")
    if _has("techniques"):
        # ID-only catalog, and only when techniques itself
        # is the named problem (fix233: the full catalog
        # detail is what bloated every correction re-ask).
        hints.append(
            "techniquesは次のidから2-6個（IDのみ）: "
            + "/".join(sorted(
                x for x in VALID_TECHNIQUES
                if x not in PRESENTATION_EXCLUDED_TECHNIQUES)))
    if _has("neg_"):
        hints.append(
            "negは最大4個: " + "/".join(NEG_TECHNIQUES))
    return hints


def shortened_reask_prompt(shot_prompt, problems=(),
                          attempt=None):
    """fix232: JSON-parse-failure re-ask.  fix224 sent
    shot_prompt[:2500], which is Tier1 principles + the
    usage table: the output schema (field names) sits
    near the end (~char 9237 of ~13212 measured), so
    the shortened ask never told the AI which fields
    to return.  Keep the schema tail plus the named
    problems; drop the material in between.
    fix233: also name the concrete valid values."""
    text = str(shot_prompt or "")
    idx = text.find("# 出力形式")
    schema = text[idx:] if idx >= 0 else text[-4000:]
    named = ", ".join(str(x) for x in (problems or [])[:16])
    hints = _correction_value_hints(problems)
    return (
        "# 短縮再質問 (fix232"
        + (f" attempt={attempt}" if attempt is not None
           else "") + ")\n"
        "前回JSONが途中で切れたか壊れた。必須フィールドを"
        "先に、reasonは書かず、shots 1件のJSONのみ短く"
        "返してください。"
        + (f"前回の不足/不正: {named}。" if named else "")
        + (("具体値: " + "。".join(hints) + "。")
           if hints else "")
        + "\n\n" + schema)


# fix233: context lines kept in a correction re-ask, in
# keep-priority order (later = dropped first when the
# 5000-token shot budget would be exceeded).
_CORRECTION_CONTEXT_PREFIXES = (
    "# 対象:",
    "- キル:",
    "- 必須: dominant_color",
    "- 全体neg_profile",
    "- 構成配分",
    "- 編集計画:",
    "- 使用禁止（前ショットと同じ値）",
    "- 前ショットまでの選択:",
    "- 音楽文脈",
)


def correction_reask_prompt(shot_prompt, problems=(),
                            attempt=None, extra="",
                            instruction=None):
    """fix233: slim correction re-ask within budget.

    montage_58 shot-006: the correction re-ask resent the
    whole shot prompt (catalog detail, usage table,
    janetto material, diversity notes: 16058 chars /
    6069 est. tokens, budget 5000) plus a correction
    suffix, and the 4B answer degraded each attempt
    (attempt1 only push_in_curve:ease_in wrong, attempt2
    dropped camera_preset/camera_keyframes/zoom_*).
    The AI already directed this shot once; a correction
    only needs the named problems, their concrete valid
    values, the shot context, and the required schema.
    Catalog detail is dropped (technique IDs only, and
    only when techniques itself is named); the schema
    tail is always kept whole.  Extra correction text
    (diversity dictionary etc.) is kept unless the
    budget forces trimming it, never the schema."""
    text = str(shot_prompt or "")
    idx = text.find("# 出力形式")
    schema = text[idx:] if idx >= 0 else text[-4000:]
    named = ", ".join(str(x) for x in (problems or [])[:16])
    hints = _correction_value_hints(problems)
    header = (
        "# 訂正再質問 (fix233"
        + (f" attempt={attempt}" if attempt is not None
           else "") + ")\n"
        + (f"前回の不足/不正: {named}。\n" if named else "")
        + ((instruction or (
            "前回の選択（camera_preset/techniques/色/速度等）"
            "は維持し、不足/不正のフィールドだけ直すこと。"))
           + "shots 1件に全必須フィールドを入れてJSONのみ"
           "返してください。reasonは省略可"
           "（書くなら40字以内）。")
        + (("\n具体値: " + "。".join(hints) + "。")
           if hints else ""))
    context = []
    for prio, prefix in enumerate(
            _CORRECTION_CONTEXT_PREFIXES):
        for line in text.splitlines():
            if line.startswith(prefix):
                context.append((prio, line))
                break
    extra = str(extra or "").strip()
    budget = PROMPT_BUDGET_TOKENS["shot"]
    def _assemble(ctx, ext):
        parts = [header]
        parts += [line for _prio, line in ctx]
        if ext:
            parts.append(ext)
        parts.append(schema)
        return "\n".join(parts)
    while context and estimate_tokens(
            _assemble(context, extra)) > budget:
        context.pop()  # lowest keep-priority last
    out = _assemble(context, extra)
    while extra and estimate_tokens(out) > budget:
        # Trim extra correction prose only; header (named
        # problems + concrete values) and schema stay.
        excess = estimate_tokens(out) - budget
        extra = extra[:max(0, len(extra) - excess * 2 - 16)]
        out = _assemble(context, extra)
    return out


# fix237: fields filming cannot execute without (replay_
# film / solve_camera raise under ai_required, and apply
# has no dropped-incomplete escape for them).  A current-
# shot problem naming one is always hard, whatever warn
# mark its text also matches; the per-shot loop then
# re-asks only that shot.  Past-shot problems stay warn
# in classify (fix224: re-asking the current shot cannot
# fix them) -- checkpoint resume re-judges those shots
# themselves instead (fix237 hole replacement below),
# and assembled/cache classification (no current_shot)
# keeps them hard so they never reach filming.
EXECUTION_REQUIRED_FIELDS237 = (
    "camera_preset", "camera_track_target",
    "target_focus", "target_focus_fallback")


def _problem_field237(text):
    m = re.match(r"shot-\d+:([a-z_]+)", str(text))
    return m.group(1) if m else None


def execution_required_problems237(problems):
    """fix237: subset naming a filming-execution field."""
    return [p for p in (problems or [])
            if _problem_field237(p)
            in EXECUTION_REQUIRED_FIELDS237]


def classify_validation_problems(problems, current_shot=None):
    """fix224: (hard, warn) split.  A problem naming a
    different shot than current_shot is always warn: past
    checkpointed shots cannot be fixed by re-asking the
    current one (montage_57 attempt10 shot-010 died on
    shot-001 zoom offset + orbit_left x9 concentration).
    fix232: callers must pass current_shot (the per-shot
    call site never did, so this rule never fired) and
    relabel single-candidate problems first, or the
    current shot's own problems masquerade as shot-001.
    Hard = current-shot execution-impossible only."""
    hard, warn = [], []
    cur = None
    if current_shot is not None:
        cur = _problem_shot_number(current_shot) \
            if isinstance(current_shot, str) \
            else int(current_shot)
    for prob in problems or []:
        text = str(prob)
        num = _problem_shot_number(text)
        past = cur is not None and num is not None \
            and num != cur
        _fld = _problem_field237(text)
        if not past and (text.startswith("shots") or _fld == "not_dict"
                or _fld in EXECUTION_REQUIRED_FIELDS237
                or (_fld or "").startswith("push_in_")
                or (_fld == "subject_occupancy_target_pct"
                    and ":" not in text.split(":", 1)[-1])):
            # fix238: these stay hard (fix234/235 tests):
            # push_in envelope and underivable occupancy
            # have no executable shot without them.
            hard.append(prob)
        elif past or is_deadline_problem(text) or any(
                m in text for m in _WARN_PROBLEM_MARKS224):
            warn.append(prob)
        else:
            # fix238: hard is filming-execution fields only
            # (handled above).  Numeric range, vocabulary
            # and missing presentation fields normalise /
            # warn-accept at apply (absent = that effect
            # absent, never a program default), so a new
            # field name can no longer stop the attempt
            # (montage_58/59: one new hard field per try).
            warn.append(prob)
    return hard, warn


def camera_gate_requestion_plan(gate_problems, asked_dims):
    """fix153: (rounds, dims) for the assembled gate.

    0 rounds when every gate dimension was already named
    in a per-shot correction (montage_33: shots 008/009
    burned 5 attempts each, then CAMERA-GATE re-asked the
    same concentration/combo problems for 133s and
    WARN-accepted).  Otherwise exactly 1 round, one
    attempt per offending shot, no allocation escape.
    WARN-accept of AI judgment stands either way."""
    dims = diversity_problem_dimensions(gate_problems)
    if gate_problems and dims and dims <= set(asked_dims or ()):
        return 0, dims
    return (1 if gate_problems else 0), dims


def camera_gate_severity(rows, skillshot_count=None):
    """fix149: total diversity deficit (0 = gate satisfied).
    Used to accept only re-question answers that actually
    improve the gate (montage_33 shot-010 re-chose
    effect=none and was accepted, wasting the one round).

    Kill-effect dimension is conditional (DeepSeek review):
    all-none is a legitimate janetto-style choice and passes;
    once a non-none kind is used, at least 2 kinds must
    appear.  Slow usage and preset concentration are the
    dimensions Aimin actually complained about (no slow,
    same angle); both are numeric/field choices the AI can
    always satisfy, with deadline prevention + allocation
    escape, so they are not another hard stopper."""
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    n = len(rows)
    if n < 4:
        return 0
    combos = [_row_combo(r) for r in rows]
    uniq = {c for c in combos if c}
    severity = max(0, 3 - len(uniq))
    run = 1
    for i in range(1, len(combos)):
        run = run + 1 if combos[i] and \
            combos[i] == combos[i - 1] else 1
        if run > 3:
            severity += 1
    kinds, _ke_non_none = _kill_effect_gate_state(rows)
    if len(kinds) == 1 and _ke_non_none >= 3:
        severity += 1
    if _skillshot_color_applies(rows, skillshot_count):
        colors = {r.get("skillshot_color") for r in rows
                  if r.get("skillshot_color")}
        severity += max(0, 2 - len(colors))
    severity += max(
        0, _slow_target(n)
        - sum(1 for r in rows if _row_is_slow(r)))
    from collections import Counter as _C
    presets = [r.get("camera_preset") for r in rows
               if r.get("camera_preset")]
    if presets:
        severity += max(
            0, _C(presets).most_common(1)[0][1]
            - _preset_cap(n))
    return severity


def camera_diversity_hard_gate(rows, skillshot_count=None):
    """fix146 hard gate (montage_32: viewpoint combos 2,
    kill_effect 1, skillshot_color cyan 10/10 reached the
    video because diversity was soft scoring only).

    Returns (problems, offending_indices).  The program never
    chooses a replacement: caller re-asks the AI by name for
    the offending shots, and stops if still violating.
    Small plans (<4) are exempt from variety minimums.

    fix149 audit (montage_33 attempt3 + DeepSeek review):
    - kill_effect counts ALL effective kinds per shot, none
      excluded, and is CONDITIONAL: all-none passes (a
      legitimate no-effects choice, not in Aimin's
      complaint); one kind only is the monotony to fix
      (unique>=2 once effects are used).  The old >=3 gate
      also re-asked only 2 shots for a deficit of 3, so it
      was mathematically unsatisfiable in its own round.
    - skillshot_color is guarded by skillshot count: 0-1
      skillshot kills cannot owe colour diversity.
    - slow usage (>=30% deep-slow shots) and preset
      concentration (max preset <= half) are Aimin's actual
      complaint (no slow / same angle); both are field
      choices with deadline prevention and an allocation
      escape, never a program choice.
    - offending lists enough shots to cover each deficit;
      every >3 viewpoint run contributes break points."""
    from collections import Counter as _C
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    problems, offending = [], []
    n = len(rows)
    if n < 4:
        return problems, offending
    combos = [_row_combo(r) for r in rows]
    uniq = {c for c in combos if c}
    if len(uniq) < 3:
        problems.append(
            f"viewpoint_combo_unique={len(uniq)}<3")
        need = 3 - len(uniq)
        if combos:
            top = _C([c for c in combos if c]).most_common(1)
            pool = [i for i, c in enumerate(combos)
                    if top and c == top[0][0]]
            if not pool:
                pool = list(range(n))
            offending += pool[-need:]
    run = 1
    for i in range(1, n):
        run = run + 1 if combos[i] and \
            combos[i] == combos[i - 1] else 1
        if run > 3:
            if not any(p.startswith(
                    "viewpoint_combo_consecutive")
                    for p in problems):
                problems.append(
                    f"viewpoint_combo_consecutive>{3}@{i}")
            if (run - 4) % 4 == 0:
                offending.append(i)
    kinds, _ke_non_none = _kill_effect_gate_state(rows)
    if len(kinds) == 1 and _ke_non_none >= 3:
        problems.append(
            f"kill_effect_unique={len(kinds)}<2"
            f"(non_none_shots={_ke_non_none}>=3)")
        # one more distinct kind: prefer a none shot (adds a
        # kind), else a shot repeating the sole kind.
        pool = [i for i, r in enumerate(rows)
                if not _row_effect_kinds(r)]
        if not pool:
            pool = [i for i, r in enumerate(rows)
                    if _row_effect_kinds(r) == kinds]
        pool = sorted(pool, key=lambda i: (
            i in (0, n - 1), abs(i - n // 2)))
        offending += pool[:1]
    if _skillshot_color_applies(rows, skillshot_count):
        colors = [r.get("skillshot_color") for r in rows]
        col_uniq = {c for c in colors if c}
        if len(col_uniq) < 2:
            problems.append(
                f"skillshot_color_unique={len(col_uniq)}<2")
            need = 2 - len(col_uniq)
            if colors:
                top = _C([c for c in colors
                          if c]).most_common(1)
                pool = [i for i, c in enumerate(colors)
                        if top and c == top[0][0]]
                if not pool:
                    pool = list(range(n))
                offending += pool[-need:]
    slow_count = sum(1 for r in rows if _row_is_slow(r))
    if slow_count < _slow_target(n):
        problems.append(
            f"slow_usage={slow_count}<{_slow_target(n)}")
        need = _slow_target(n) - slow_count
        pool = [i for i, r in enumerate(rows)
                if not _row_is_slow(r)]
        pool = sorted(pool, key=lambda i: (
            i in (0, n - 1), abs(i - n // 2)))
        offending += sorted(pool[:need])
    presets = [r.get("camera_preset") for r in rows]
    preset_counts = _C([p for p in presets if p])
    if preset_counts:
        top, cnt = preset_counts.most_common(1)[0]
        if cnt > _preset_cap(n):
            problems.append(
                f"camera_preset_max={top}x{cnt}"
                f">{_preset_cap(n)}")
            pool = [i for i, p in enumerate(presets)
                    if p == top]
            offending += pool[-(cnt - _preset_cap(n)):]
    return problems, sorted(set(offending))


def diversity_deadline_problems(prev_choices, cand, index,
                                total_shots,
                                skillshot_count=None):
    """fix149 per-shot feasibility gate: name the problem on
    the shot where diversity becomes mathematically
    impossible, not at the assembled gate after all shots.

    Dimensions (all satisfiable field choices, dictionary in
    _diversity_correction_text, AI re-chooses):
    - kill_effect conditional: all-none stays legitimate;
      only when exactly one kind is in use and no shots
      remain to add a second is the candidate named.
    - viewpoint combo unique>=3 deadline + run-of-4.
    - skillshot_color unique>=2 deadline, guarded by
      skillshot count (0-1 skillshots exempt).
    - slow usage target deadline.
    - camera_preset concentration cap (candidate making one
      preset exceed half the plan is named immediately).
    Plans <4 shots are exempt, matching the hard gate."""
    total = int(total_shots) if _is_number(total_shots) else 0
    if total < 4 or not isinstance(cand, dict):
        return []
    prev = [r for r in (prev_choices or [])
            if isinstance(r, dict)]
    remaining = max(0, total - int(index) - 1)
    problems = []
    kinds, _ke_non_none = _kill_effect_gate_state(
        prev + [cand])
    # fix151 early allocation: name the deficit while one
    # spare shot still exists (remaining<=1), not only at
    # remaining==0.  montage_33 shot-010 had FOUR dimensions
    # converge on the last shot (kill_effect unique=1,
    # combo 4-in-row, slow 2<3, preset orbit_rightx6>5);
    # each was individually feasible until the end, so none
    # was named earlier, and the AI fixed subsets per attempt
    # while regressing others (attempt3 left only
    # kill_effect, attempt4 regressed to three problems).
    if len(kinds) == 1 and _ke_non_none >= 3 \
            and remaining <= 1:
        problems.append(
            "kill_effect_diversity_deadline:"
            f"unique={len(kinds)}<2,"
            f"non_none_shots={_ke_non_none}>=3,"
            f"remaining={remaining}")
    combos = {_row_combo(r) for r in prev if _row_combo(r)}
    cand_combo = _row_combo(cand)
    if cand_combo:
        combos.add(cand_combo)
    if len(combos) < 3 and len(combos) + remaining <= 3:
        problems.append(
            f"viewpoint_combo_diversity_deadline:"
            f"unique={len(combos)}<3,remaining={remaining}")
    if cand_combo and len(prev) >= 3 and all(
            _row_combo(r) == cand_combo for r in prev[-3:]):
        problems.append(
            f"viewpoint_combo_consecutive4:{cand_combo}")
    elif cand_combo and remaining <= 1 and len(prev) >= 2 \
            and all(_row_combo(r) == cand_combo
                    for r in prev[-2:]):
        # fix151: third in a row with <=1 shot left forces
        # the last shot to break the run on top of every
        # other deadline; break it here instead.
        problems.append(
            "viewpoint_combo_consecutive3_deadline:"
            f"{cand_combo},remaining={remaining}")
    if _skillshot_color_applies(
            prev + [cand], skillshot_count):
        colors = {r.get("skillshot_color") for r in prev
                  if r.get("skillshot_color")}
        if cand.get("skillshot_color"):
            colors.add(cand["skillshot_color"])
        if len(colors) < 2 and len(colors) + remaining <= 2:
            problems.append(
                f"skillshot_color_diversity_deadline:"
                f"unique={len(colors)}<2,remaining={remaining}")
    slow_count = sum(1 for r in prev if _row_is_slow(r)) \
        + (1 if _row_is_slow(cand) else 0)
    # fix153: slow already at target must not be named
    # (montage_33 shot-010 logged slow=3<3 remaining=0;
    # 3 meets >=3).  Name only a real deficit that every
    # remaining shot must cover.
    if slow_count < _slow_target(total) and \
            slow_count + remaining <= _slow_target(total):
        problems.append(
            f"slow_usage_deadline:slow={slow_count}"
            f"<{_slow_target(total)},remaining={remaining}")
    # fix218: name monotony while a spare shot remains
    # (deadline type: best-of-2, then WARN-accept).
    for _f218 in ("transition_mask", "zoom_type",
                  "zoom_endpoint_timing",
                  "merihari_profile"):
        _vals218 = {r.get(_f218) for r in prev
                    if r.get(_f218)}
        if cand.get(_f218):
            _vals218.add(cand.get(_f218))
        if len(_vals218) == 1 and len(prev) >= 2 \
                and remaining <= 1:
            problems.append(
                f"{_f218}_diversity_deadline:"
                f"unique=1<2,remaining={remaining}")
    preset = cand.get("camera_preset")
    if preset:
        count = 1 + sum(
            1 for r in prev
            if r.get("camera_preset") == preset)
        if count > _preset_cap(total) or (
                count == _preset_cap(total)
                and 1 <= remaining <= 2):
            # fix151: reaching the cap with shots still to
            # come bans this preset for every later shot and
            # stacks onto the last shot's other deadlines
            # (orbit_right hit cap=5 at shot-009, shot-010
            # then owed preset+combo+slow+kill_effect at
            # once).  Name it at the cap, spread the change.
            problems.append(
                f"camera_preset_concentration:"
                f"{preset}x{count}>{_preset_cap(total)}")
    return problems


def diversity_allocation_note(prev_choices, index, total):
    """fix151: measured deficits vs remaining opportunities,
    shown in every shot prompt so required changes are
    distributed over the remaining shots instead of
    converging on the last one.  Arithmetic only; the AI
    chooses the values."""
    total = int(total) if _is_number(total) else 0
    if total < 4:
        return ""
    prev = [r for r in (prev_choices or [])
            if isinstance(r, dict)]
    opportunities = max(1, total - int(index))
    kinds, _ke_non_none = _kill_effect_gate_state(prev)
    combos = {_row_combo(r) for r in prev if _row_combo(r)}
    slow = sum(1 for r in prev if _row_is_slow(r))
    from collections import Counter as _C
    presets = _C([r.get("camera_preset") for r in prev
                  if r.get("camera_preset")])
    needs = []
    if len(kinds) == 1 and _ke_non_none >= 3:
        needs.append(
            f"kill_effect新種1つ(現在{sorted(kinds)}のみ"
            f"non-none{_ke_non_none}ショット、"
            f"残り{opportunities}ショットで1回必須)")
    elif len(kinds) == 1:
        needs.append(
            f"kill_effect現在{sorted(kinds)}のみ"
            f"(non-none{_ke_non_none}ショット<3は可、"
            "3ショット以上使うなら新種も検討)")
    if len(combos) < 3:
        needs.append(
            f"viewpoint新組み合わせ{3 - len(combos)}つ"
            f"(現在{len(combos)}種、残り{opportunities})")
    if slow < _slow_target(total):
        needs.append(
            f"スローあと{_slow_target(total) - slow}ショット"
            f"(現在{slow}/{_slow_target(total)}、"
            f"残り{opportunities})")
    if presets:
        # fix224: always show preset use counts so the AI
        # can see concentration building (orbit_left x9 in
        # montage_57 was invisible until the cap fired).
        needs.append(
            "camera_preset使用回数: " + ", ".join(
                f"{k}x{v}" for k, v in
                presets.most_common()))
        top, cnt = presets.most_common(1)[0]
        if cnt >= _preset_cap(total) - 1:
            needs.append(
                f"camera_preset={top}は{cnt}回使用済み"
                f"(上限{_preset_cap(total)}、これ以上増やすと"
                "最終ショットに制約が集中する)")
    for _f218 in ("transition_mask", "zoom_type",
                  "zoom_endpoint_timing",
                  "merihari_profile"):
        _vals218 = {r.get(_f218) for r in prev
                    if r.get(_f218)}
        if len(_vals218) == 1 and len(prev) >= 2:
            needs.append(
                f"{_f218}現在{sorted(_vals218)}のみ"
                "（場面で別種も検討）")
    if not needs:
        return ("- 締切配分: 多様性の不足なし。"
                f"残り{opportunities}ショット")
    # fix151 deadline budget pacing (DeepSeek): pressure =
    # deficit units / remaining opportunities.  Surface it
    # from mid shots so violations never pile onto the
    # final shot (montage_33 shot-010 owed four at once).
    _deficit = (
        (1 if len(kinds) == 1 and _ke_non_none >= 3
         else 0)
        + max(0, 3 - len(combos))
        + max(0, _slow_target(total) - slow)
        + (1 if presets and presets.most_common(1)[0][1]
           >= _preset_cap(total) - 1 else 0))
    _pressure = _deficit / opportunities
    _level = ("final（このショットで必ず不足を減らす）"
              if opportunities <= 2 and _deficit
              else "urgent（このショットで不足を減らす）"
              if _pressure >= 0.5
              else "warn（残りで分散して解消する）")
    return ("- 締切配分（不足を残りへ分散、最終に残さない）: "
            f"pressure={_pressure:.2f} "
            f"(不足{_deficit}/残り{opportunities}) {_level}: "
            + "、".join(needs))


def catalog_use_note(prev_choices, neg_profile=None):
    """fix151/220: encourage wide catalog use by presentation
    (unused count + accel/slow dictionary), never a hard stop
    for monotony.  fix220 trim: unused ids themselves are in
    the usage table + featured/rest catalog above."""
    counts = technique_usage_counts(prev_choices)
    banned = neg_banned_techniques(neg_profile or []) \
        | PRESENTATION_EXCLUDED_TECHNIQUES
    unused = [t for t in VALID_TECHNIQUES
              if t not in banned and not counts.get(t)]
    return ("- 技術カタログ活用: 全演出はあなたの判断。"
            f"未使用id{len(unused)}件（使用回数表・カタログ参照）"
            "を優先検討し系統を散らすこと。加速も含め緩急を"
            "付ける: spd_ramp_up/speed_ramp_fast（加速）、"
            "spd_slow_kill/speed_ramp_slow（スロー）、"
            "キル前加速→キル瞬間スロー等、場面で選ぶ")


def _diversity_correction_text(problems, other_rows,
                               neg_profile=None):
    """fix149 concrete dictionary for diversity corrections.

    The fix146 gate re-question only said "choose something
    different": montage_33 shot-010 answered effect=none
    again and shot-009 answered with a neg conflict, and the
    run stopped.  Name the current used values, the exact
    unused eligible values, and the field mechanics (a
    kill-effect technique id overrides the declared field).
    The AI still chooses which value; this is a dictionary,
    not an assignment."""
    text = " ".join(str(p) for p in problems or [])
    rows = [r for r in (other_rows or [])
            if isinstance(r, dict)]
    neg = list(neg_profile or [])
    parts = []
    _dims = [d for d in ("kill_effect", "viewpoint_combo",
                         "skillshot_color", "slow_usage",
                         "camera_preset") if d in text]
    if len(_dims) >= 2:
        # fix151: montage_33 shot-010 fixed subsets per
        # attempt and regressed the rest (attempt3: only
        # kill_effect left; attempt4: three problems back).
        # fix153 trim: same instruction, shorter prose
        # (dictionary values below are unchanged).
        parts.append(
            f"同時充足必須: {_dims}を1回の回答で全部同時に"
            "満たすこと。満た済み条件は維持し不足分だけ変える。"
            "順序: preset/viewpoint→speed_ramp_slow→"
            "kill_effect宣言")
    if "kill_effect" in text:
        used = set()
        for r in rows:
            used |= _row_effect_kinds(r)
        unused = eligible_kill_effects(neg, used)
        tech = _kill_effect_technique_ids(unused, neg)
        tech_text = "; ".join(
            f"{eff}={'/'.join(tech[eff])}"
            for eff in unused if eff in tech)
        if used:
            parts.append(
                "kill_effect必須: 現在"
                f"{sorted(used)}の1種だけ。このショットは"
                "none禁止、未使用から正確に1つ選ぶこと: "
                f"{unused}。変換idを入れる場合は変換先が"
                "有効になるので選んだ値と一致させること。"
                f"変換id対応: {tech_text or 'なし'}。"
                "変換id無しなら宣言が有効")
        else:
            parts.append(
                "kill_effect必須: 全ショットnoneなら可だが、"
                "使う場合は全体で2種以上必要。このショットで"
                "1種だけ入れるなら、もう1種も変換idで入れる"
                "か、kill_effect=noneに戻すこと。選べる値: "
                f"{unused}。変換id対応: {tech_text or 'なし'}")
    if "viewpoint_combo" in text:
        used = sorted({_row_combo(r) for r in rows
                       if _row_combo(r)})
        examples = [
            list(c) for c in VIEWPOINT_COMBO_EXAMPLES
            if "->".join(c) not in used][:4]
        parts.append(
            "viewpoint_sequence必須: 全体で組み合わせ3種以上・"
            f"同じ組み合わせ4連続禁止。使用済み={used}。"
            "このショットは使用済みに無い組み合わせを選ぶ"
            f"こと。候補例（この中からでも他でもよい）: "
            f"{examples}")
    if "skillshot_color" in text:
        used = sorted({r.get("skillshot_color") for r in rows
                       if r.get("skillshot_color")})
        unused = [c for c in VALID_SS_COLORS
                  if c not in used]
        parts.append(
            "skillshot_color必須: 全体で2種以上が必要で、"
            f"使用済み={used}。このショットは未使用の"
            f"{unused}から正確に1つ選ぶこと")
    if "slow_usage" in text:
        parts.append(
            "スロー必須: このショットはspeed_ramp_slowを"
            "0.50〜0.65の範囲で選ぶか、techniquesに"
            "spd_slow_killを含めること（キル瞬間スロー。"
            "neg_no_shakeはシェイクだけ禁止でスローは許可）")
    if "camera_preset" in text:
        from collections import Counter as _C
        counts = _C([r.get("camera_preset") for r in rows
                     if r.get("camera_preset")])
        # fix153 trim: preset names already in output format.
        parts.append(
            "camera_preset必須: 同じpresetが全体の半分を"
            f"超えないこと。使用回数={dict(counts)}。"
            "使用回数の少ないpresetを選ぶこと")
    for _f218, _valid218 in (
            ("transition_mask", VALID_TRANSITION_MASKS),
            ("zoom_type", VALID_ZOOM_TYPES),
            ("zoom_endpoint_timing",
             VALID_ZOOM_ENDPOINT_TIMINGS),
            ("merihari_profile", VALID_MERIHARI_PROFILES)):
        if f"{_f218}_diversity" in text:
            _used218 = sorted({r.get(_f218) for r in rows
                               if r.get(_f218)})
            _unused218 = [v for v in _valid218
                          if v not in _used218]
            parts.append(
                f"{_f218}多様性: 現在{_used218}のみ。"
                "場面に合うなら未使用から選ぶこと: "
                f"{_unused218}（意図した統一ならそのままでも"
                "よいが、理由をreasonに書くこと）")
    if neg:
        extra = []
        if "neg_no_shake" in neg:
            extra.append("shake=0必須、シェイク技法禁止")
        if "neg_no_extra_fx" in neg:
            extra.append(
                "fx_*は最大1個まで。kill_effectは宣言"
                "フィールドだけでも有効になるので、新種を"
                "入れる時にfx_*変換idを追加する必要はない"
                "（変換idを入れるなら他のfx_*を外して"
                "合計1個にすること）")
        if "neg_no_flash" in neg:
            extra.append(
                "flash_brightness=0、bloom_opacity=0、"
                "kill_effectにflash/bloom_burst/"
                "monochrome_flash禁止")
        parts.append(
            f"neg_profile={neg}に矛盾しないこと"
            + ("（" + "、".join(extra) + "）" if extra else ""))
    return "。".join(parts) + ("。" if parts else "")

def missing_master_fields(result, n_shots):
    """fix110: master-only AI decisions gate (music interpretation,
    per-shot edit plan, output plan).  Missing pieces used to fall
    back to program rule values; now they are correction-retried /
    abort like every other creative field."""
    missing = []
    if not isinstance(result, dict):
        return ["master_result"]
    interp = result.get("music_interpretation")
    if not isinstance(interp, dict):
        missing.append("music_interpretation")
    else:
        for f in ("climax_time", "drop_time"):
            if not _is_number(interp.get(f)):
                missing.append(f"music_interpretation.{f}")
    edit = result.get("edit_plan")
    if not isinstance(edit, list) or len(edit) < n_shots:
        missing.append("edit_plan")
    else:
        for i, row in enumerate(edit[:n_shots]):
            if not isinstance(row, dict):
                missing.append(f"edit_plan[{i}]")
                continue
            for f in ("shot_duration_seconds", "pre_kill_seconds",
                      "transition_seconds"):
                if not _is_number(row.get(f)):
                    missing.append(f"edit_plan[{i}].{f}")
            if row.get("cut_on") not in VALID_CUT_ON:
                missing.append(f"edit_plan[{i}].cut_on")
            if row.get("kill_on") not in VALID_KILL_ON:
                missing.append(f"edit_plan[{i}].kill_on")
            if row.get("transition_in") not in VALID_TRANSITIONS:
                missing.append(f"edit_plan[{i}].transition_in")
            if row.get("source") not in VALID_SOURCES:
                missing.append(f"edit_plan[{i}].source")
    # fix125: kill_order alone is not enough; every kill needs
    # the AI's role+reason.  A 1-kill plan has no intro/outro
    # structure to state, so it is exempt here (the strict
    # checker kill_order_reason_problems still validates it).
    if n_shots >= 2:
        missing += kill_order_reason_problems(
            result, n_shots, strict_kill_index=False)
    # fix130 composition structure: present-but-broken
    # shot_groups / dominant_color_plan / finale_style are
    # named correction problems.  Absent fields derive the
    # old shape (singleton groups, climax finale) in
    # validate_master_plan and are flagged _derived there;
    # colour/cut-interval diversity stays scored guidance
    # (composition_problems), not a hard stop.
    _groups, _gprob, _gd = normalize_shot_groups(
        result.get("shot_groups"), n_shots,
        kill_order=result.get("kill_order"))
    missing += _gprob
    _plan, _cprob, _cd = normalize_dominant_color_plan(
        result.get("dominant_color_plan"), n_shots)
    missing += _cprob
    # fix154: dominant-colour diversity/consistency is AI
    # judgment (janetto base+accent); structural validity
    # above (length/valid values) is the only hard check.
    # Soft notes are logged at global-ok, never rejected.
    _style, _sd, _sprob = normalize_finale_style(
        result.get("finale_style"))
    missing += _sprob
    # fix131: neg_profile required declaration (empty list =
    # impact type) + plan-level neg gates (xfade seconds,
    # cut cadence).  Absence re-asks; never derived.
    missing += neg_global_problems(result, n_shots)
    # fix116: AI allocates the total capture-pass budget first.
    _budget = result.get("total_pass_budget")
    if not (_is_number(_budget)
            and n_shots <= _budget <= n_shots + 7):
        missing.append("total_pass_budget")
    out = result.get("output_plan")
    if not isinstance(out, dict):
        missing.append("output_plan")
    else:
        # fix210: ducking/fades are prohibited (Aimin), so they
        # are NOT required AI decisions; bgm/game balance is
        # executed by lowering BGM only (one_click._game_balance).
        for f in ("bgm_volume", "game_volume", "beat_pulse"):
            if not _is_number(out.get(f)):
                missing.append(f"output_plan.{f}")
    return missing


def _correction_prompt(prompt, missing):
    return prompt + (
        "\n\n# Correction (required fields missing)\n"
        "The previous answer was missing/invalid required "
        "per-shot AI decisions: " + ", ".join(missing[:20]) + ". "
        "Return the full JSON again with EVERY shot containing "
        "ALL required per-shot fields from the output format "
        "(tier, lut, camera_preset, camera_distance_mult, "
        "camera_yaw_offset_deg, camera_base_yaw_deg, "
        "camera_pitch_deg, "
        "camera_track_target, target_focus, "
        "target_focus_fallback, punch_strength, transition_in, "
        "speed_ramp_slow, speed_ramp_fast, skillshot_color, "
        "skillshot_timing, "
        "skillshot_emphasis, effect_enhance_strength "
        "(0-1), effect_enhance_window_before (0.05-0.40), "
        "effect_enhance_window_after (0.10-0.60), "
        "saturation, contrast, "
        "bloom_opacity, shake, flash_brightness, "
        "cinema_bar_fraction, viewpoint_sequence (1-3 preset "
        "names), kill_effect, beat_effect, techniques "
        "(2-6 catalog ids; unknown ids, >6 ids, >2 "
        "kill-effect-mapped ids and cancelling pairs are "
        "named violations you must drop/replace), "
        "shake_intensity (weak|medium|strong), "
        "subject_occupancy_target_pct, emphasis_primary, "
        "dominant_color, push_in_rate_pct_per_s, "
        "push_in_duration_s, push_in_curve "
         "(accelerate|ease_in|ease_out|ease_in_out|"
         "smoothstep|linear), "
        "pull_back_after_push, transition_mask, "
        "transition_mask_seconds, "
        "transition_mask_strength, zoom_type, "
        "zoom_endpoint_timing, zoom_endpoint_offset_s, "
        "zoom_peak_pct, merihari_profile, "
        "merihari_hold_before_s, merihari_push_seconds, "
        "merihari_hold_after_s, merihari_pull_seconds, "
        "merihari_strength), plus "
        "neg (max 4 neg_* ids, separate from techniques; "
        "declared neg must not contradict techniques/fields), "
        "music_interpretation, shot_groups, "
        "dominant_color_plan, finale_style, neg_profile "
        "(required declaration, empty list allowed), "
        "edit_plan and output_plan when the format asks for them. "
        "Never use the same camera_preset three shots in a row. "
        "Techniques must be catalog ids: "
        + "/".join(sorted(
            t for t in VALID_TECHNIQUES
            if t not in PRESENTATION_EXCLUDED_TECHNIQUES))
        + ". "
        "Do not omit any shot. "
        # fix213: retry-rate reduction by presentation only;
        # no program completion of AI judgment.
        "CHECKLIST before answering: for EVERY shot verify "
        "each named missing/invalid field above is present "
        "with a valid value, techniques are 2-6 catalog ids "
        "with no cancelling pair, and no field from the "
        "output format is omitted. Fix only by your own "
        "choice; return complete JSON, not a diff.")


def _cache_inputs(key):
    """fix210 determining inputs recorded in the cache header;
    the key itself already hashes model/catalog/plan."""
    return {"plan_cache_key": key, "model": AI_MODEL,
            "catalog": _TECHNIQUE_CATALOG_FINGERPRINT,
            "cache_version": CACHE_VERSION,
            "checkpoint_version": 210}


def _cache_get(key):
    p = _cache_dir() / f"{key}.json"
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            # fix210: header-verified reuse only; legacy raw
            # cache files miss and the AI re-asks.
            from .stabilize209 import cache_header_ok
            if not cache_header_ok(
                    data.get("_checkpoint_header"),
                    _cache_inputs(key)):
                return None
            plan = data.get("plan")
            return plan if isinstance(plan, dict) else None
    except Exception as _exc:
        _except_log("ai_plan_cache_read", _exc, once=True)
        return None
    return None


def _cache_set(key, data):
    # Best-effort: a failed cache write (read-only home, full
    # disk, Japanese path issue) must not discard a good AI
    # result that was already obtained.
    try:
        from .stabilize209 import cache_key as _ck210
        inputs = _cache_inputs(key)
        p = _cache_dir() / f"{key}.json"
        p.write_text(
            json.dumps(
                {"_checkpoint_header": {
                    "key": _ck210(inputs), "inputs": inputs},
                 "plan": data},
                ensure_ascii=False, indent=2),
            encoding="utf-8")
    except Exception as _exc:
        _except_log("ai_plan_cache_write", _exc, once=True)


def _checkpoint_path(key):
    return _cache_dir() / f"{key}.checkpoint.json"


def _checkpoint_get(key):
    """fix221 per-shot AI checkpoint (review W-01).

    montage_56 aborted twice and discarded ~31min of AI
    direction because only the finished plan was cached.
    The checkpoint is keyed by the same determining-input
    key as the plan cache (music identity summary, kills
    incl. killer/victim, preselect indices, model, catalog
    and prompt fingerprints via _cache_key/_cache_inputs),
    so any input change misses and the AI re-asks.  Reuse
    is of the AI's own earlier answers, never program
    completion.  MONTAGE_AI_CHECKPOINT=0 disables.
    """
    if os.environ.get("MONTAGE_AI_CHECKPOINT") == "0":
        return None
    try:
        p = _checkpoint_path(key)
        if not p.is_file():
            return None
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        from .stabilize209 import cache_header_ok
        if not cache_header_ok(
                data.get("_checkpoint_header"),
                _cache_inputs(key)):
            return None
        ck = data.get("checkpoint")
        return ck if isinstance(ck, dict) else None
    except Exception as _exc:
        _except_log("ai_checkpoint_read", _exc, once=True)
        return None


def _checkpoint_set(key, payload):
    """Atomic best-effort checkpoint write (fix221)."""
    if os.environ.get("MONTAGE_AI_CHECKPOINT") == "0":
        return False
    try:
        from .stabilize209 import cache_key as _ck221
        inputs = _cache_inputs(key)
        p = _checkpoint_path(key)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {"_checkpoint_header": {
                    "key": _ck221(inputs), "inputs": inputs},
                 "checkpoint": payload},
                ensure_ascii=False),
            encoding="utf-8")
        os.replace(tmp, p)
        return True
    except Exception as _exc:
        _except_log("ai_checkpoint_write", _exc, once=True)
        return False


def _summarize_energy(curve, buckets=10):
    try:
        buckets = max(1, int(buckets))
    except (TypeError, ValueError):
        buckets = 10
    if not isinstance(curve, (list, tuple)) or not curve:
        return [0.5] * buckets
    if len(curve) > 10000:
        # A corrupt/huge curve must not stall prompt building.
        stride = len(curve) / 10000.0
        curve = [curve[int(i * stride)] for i in range(10000)]
    values = [_finite(v, 0.5) for v in curve]
    step = max(1, len(values) // buckets)
    out = []
    for i in range(buckets):
        seg = values[i * step:(i + 1) * step]
        out.append(round(sum(seg) / max(1, len(seg)), 2)
                   if seg else 0.5)
    return out


def _shot_name(shot, field):
    for ev in shot.get("events") or []:
        if isinstance(ev, dict) and ev.get(field):
            return str(ev[field])[:48]
    return "?"


def _build_prompt(shot_plan):
    if not isinstance(shot_plan, dict):
        shot_plan = {}
    music = shot_plan.get("music")
    if not isinstance(music, dict):
        music = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    energy_summary = _summarize_energy(
        music.get("energy_curve") or [])
    mux_dur = max(0.0, _finite(music.get("duration"), 30.0))
    climax_t = _finite(music.get("climax_t"), 0.0)
    mux_rel = climax_t / max(mux_dur, 1e-6)
    try:
        from .camera_presets import (
            preset_menu_text, get_preset_names)
        preset_options = preset_menu_text()
        preset_names = "|".join(get_preset_names())
    except ImportError as _exc:
        _except_log("build_prompt_preset_import", _exc,
                    once=True)
        preset_options = "  - orbit_right"
        preset_names = "orbit_right"
    try:
        from . import janetto_refs as _jr
        _ref_status = _jr.status()
    except Exception as _exc:
        _except_log("janetto_refs_status", _exc, once=True)
        _ref_status = {"ready": False, "categories": {}}
    _ref_line = (
        "# 参照フレーム: janetto/lolnam参照ライブラリ構築済み "
        f"{_ref_status.get('categories')}。完成後はVLM criticが"
        "参照フレームと比較して評価するので、上の実測基準に"
        "沿って演出すること"
        if _ref_status.get("ready") else
        "# 参照フレーム: 未構築。上のじゃねっと実測基準で判断すること")
    lines = [
        JANETTO_TIER1, "",
        technique_usage_table([]), "",
        JANETTO_STYLE_DOC, _ref_line, "",
        NEG_CATALOG_TEXT, NEG_FEW_SHOT, "",
        "あなたはLeague of Legendsモンタージュの演出家です。",
        "以下のショット計画に対し、各ショットの演出をJSONで返してください。",
        "",
        "# 音楽",
        f"- BPM: {_finite(music.get('bpm'), 120.0):.0f}",
        f"- クライマックス時刻: {climax_t:.1f}秒"
        f" (全{mux_dur:.1f}秒の{mux_rel:.0%})",
        f"- エネルギー曲線(10区間): {energy_summary}",
        "",
        "# ショット一覧",
    ]
    raw_curve = music.get("energy_curve") or []
    sorted_anchors = sorted(
        _finite(s.get("anchor_time"), 0.0) for s in shots
        if isinstance(s, dict))
    for s in shots[:500]:
        if not isinstance(s, dict):
            continue
        anchor = _finite(s.get("anchor_time"), 0.0)
        prev_anchors = [a for a in sorted_anchors if a < anchor - 1e-6]
        gap = (anchor - prev_anchors[-1]) if prev_anchors else 0.0
        out_start = _finite(s.get("output_start"), 0.0)
        out_end = _finite(s.get("output_end"), out_start)
        if isinstance(raw_curve, (list, tuple)) and raw_curve and mux_dur > 0:
            n = len(raw_curve)
            i0 = max(0, min(n - 1, int(out_start / mux_dur * n)))
            i1 = max(i0 + 1, min(n, int(out_end / mux_dur * n) + 1))
            seg = [_finite(v, 0.5) for v in raw_curve[i0:i1]]
            shot_energy = round(sum(seg) / max(1, len(seg)), 2)
        else:
            shot_energy = 0.5
        lines.append(
            f"- {str(s.get('shot_id', '?'))[:64]}: "
            f"kill@{anchor:.2f}s, "
            f"gap_from_prev_kill={gap:.2f}s, "
            f"music_energy={shot_energy:.2f}, "
            f"skillshot={bool(s.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(s.get('multi_kill_count'), 1))))}, "
            f"finale={bool(s.get('is_finale'))}, "
            f"duration={out_end - out_start:.1f}s, "
            f"killer={_shot_name(s, 'killer')}, "
            f"victim={_shot_name(s, 'victim')}")
    lines += [
        "",
        "# カメラプリセット",
        preset_options,
        "",
        TECHNIQUE_CATALOG_COMPACT,
        "",
        "# 出力形式（JSONのみ、説明文不要）",
        "{",
        '  "mood": "energetic|cinematic|dramatic",',
        '  "neg_profile": ["<neg_* id、最大4個。空リスト可>"],',
        '  "shots": [',
        '    {',
        '      "shot_id": "shot-001",',
        '      "tier": "quiet|medium|hot",',
        '      "lut": "warm|greencut|sun|haze",',
        f'      "camera_preset": "{preset_names}",',
        '      "camera_distance_mult": 1.25,',
        '      "camera_yaw_offset_deg": 0,',
        '      "camera_base_yaw_deg": 0,',
        '      "camera_pitch_deg": 42,',
        '      "camera_track_target": "protagonist|victim|midpoint",',
        '      "target_focus": {"killer": 0.7, "victim": 0.3},',
        '      "target_focus_fallback": "killer_only|victim_only|raise",',
        '      "punch_strength": 0.10,',
        '      "transition_in": "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|dissolve|zoomin|pixelize|circleopen",',
        '      "speed_ramp_slow": 0.60,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "bloom_opacity": 0.16,',
        '      "shake": 0.8,',
        '      "shake_intensity": "weak|medium|strong",',
        '      "flash_brightness": 0.15,',
        '      "saturation": 1.08,',
        '      "contrast": 1.08,',
        '      "speed_ramp_fast": 1.08,',
        '      "skillshot_emphasis": 0.7,',
        '      "effect_enhance_strength": 0.7,',
        '      "effect_enhance_window_before": 0.15,',
        '      "effect_enhance_window_after": 0.35,',
        '      "skillshot_timing": "pre_kill|kill|post_kill",',
        '      "cinema_bar_fraction": 0.06,',
        '      "viewpoint_sequence": ["wide_establish", "push_in"],',
        '      "kill_effect": "flash|ca_pulse|bloom_burst|zoom_punch|lens_barrel|lens_pincushion|edge_pop|monochrome_flash|color_invert|light_streak|afterimage|radial_blur|perspective_tilt|rotate_tilt|none",',
        '      "techniques": ["<camera系id>", "<appearance系id>", "<color/audio系id>"],',
        '      "neg": ["<neg_* id、最大4個>"],',
        '      "camera_kill_moment": {"primary_technique": "<キル時カメラ18種かシェイク5種>", "secondary_technique": null, "intensity": "weak|medium|strong", "timing": "before|at|after"},',
        '      "beat_effect": "none|camera_pulse|effect_pulse|both",',
        '      "camera_mode": "preset|free",',
        '      "camera_keyframes": [{"beat_offset": 0, "yaw": 0, "pitch": 48, "dist": 2100, "easing": "smoothstep"}],',
        '      "camera_segments": [{"beat_start": 0, "beat_end": 8, "preset": "wide_establish", "easing": "smoothstep"}],',
        '      "motion_blur": "none|low|medium|strong",',
        '      "subject_occupancy_target_pct": 10,',
        '      "emphasis_primary": "push_in|color|shake|blur|glow|none",',
        '      "dominant_color": "gold|violet|cyan|orange|red|teal|white|mono",',
        _fix218_schema('      '),
        '      "push_in_rate_pct_per_s": 25, "push_in_duration_s": 1.8,',
        '      "push_in_curve": "accelerate|ease_in|ease_out|ease_in_out|smoothstep|linear",',
        '      "pull_back_after_push": true,',
        '      "reason": "日本語で理由"',
        '    }',
        '  ]',
        "}",
        "",
        "# 判断基準",
        "- opening は medium を基本（静かな場面でも quiet 固定にしない）、"
        "finale=hot必須",
        "- 全ショットを quiet にしない。音楽エネルギーが高い/キル間隔が短い/"
        "マルチキルは hot または medium、quiet は本当に静かな遷移だけに使う",
        "- skillshotはlut=sun、punch強め(0.14-0.20)、"
        "camera_preset=close_quarter または push_in、"
        "bloom_opacity=0.24-0.34でスキル/スキンVFXの色と光を強める",
        "- multi_kill(>=2)はcamera_preset=orbit_left または orbit_right、"
        "文字は絶対に生成しない",
        "- finaleはcamera_preset=high_crane または pull_back",
        "- 静かな区間はspeed_ramp_slow=0.65-0.80、"
        "camera_preset=wide_establish または orbit_right",
        "- クライマックス付近はspeed_ramp_slow=0.55-0.65",
        "- transition_in: finale前はfadeblack、通常はfade",
        "- punch_strengthは0.06-0.22の範囲",
        "- camera_distance_mult: 0.85=寄り、1.0=標準、1.25=引き、"
        "1.35=ワイド。基本は広く見せて（1.15-1.35）決めどころだけ"
        "寄る。ずっと近い画にしない"
        "（カメラ速度2.5度/秒以下・距離フロア950はルール側で必ず守る）",
        "- 撮影カメラはあなたがショットごとに決める: camera_preset、"
        "camera_base_yaw_deg（撮影方向 -180〜180。0=青側デフォルト、±45=斜め、±90=真横、±135=赤側斜め、180=赤側/背面。全方向可。同じ青側ばかりにしない）、camera_yaw_offset_deg（その方向まわりの微調整 -30〜30）、camera_pitch_deg（俯角25〜65。"
        "25-35=ローアングルで山場/スキルキル、40-48=通常、"
        "55-65=俯瞰でワイド/導入/フィナーレ。全ショット同じ高さに"
        "しない。高さの変化自体が演出になる。オブジェクト消し"
        "nearClipで壁・地形の遮蔽はプログラムが防ぐので低く降りて"
        "よい）、camera_distance_mult、"
        "camera_track_target（追従対象: protagonist=主人公寄り、"
        "victim=被害者寄り、midpoint=2人の中点。どの場合も主人公と"
        "被害者の2人が画に入る構図をプログラムが保証する）",
        "- 追従対象の目安: 通常キル=midpoint、スキルショットで"
        "主人公の動きが主役=protagonist、被害者の倒れる瞬間を"
        "見せたい=victim、マルチキル=midpoint。主人公だけの"
        "アップにはしない（戦闘全体が見える2人構図が基本）",
        "- target_focus: キル地点の焦点を主人公と被害者のどちらに"
        "寄せるかをあなたが決める（killer+victim=1.0）。通常は"
        "killer 0.6-0.8、被害者の倒れる瞬間が主役ならvictimを上げる",
        "- target_focus_fallback: 軌道が片方しか取れない場合の代替を"
        "あなたが決める（killer_only/victim_only/raise）。"
        "判断材料: killer_onlyは主人公軌道だけでキル地点を決める"
        "（主人公が映りキル瞬間も通常は画面内）、victim_onlyは"
        "被害者軌道だけ（倒れる瞬間は確実に映るが主人公が外れる"
        "ことがある）、raiseはモンタージュ全体が停止して動画が"
        "1本もできない。片方軌道でも演出として成立するなら"
        "killer_only/victim_onlyを選び、raiseは2人構図でなければ"
        "意味がないショットだけにすること。優先順位リストでも"
        "指定できる（例: [\"killer_only\",\"victim_only\",\"raise\"]"
        "は主人公軌道が取れればそれ、無ければ被害者軌道、"
        "どちらも無ければ停止）。"
        "target_focusとtarget_focus_fallbackは必須。欠けると撮影停止",
        "- HUDはプログラム側で必ず消すので考慮不要。安全範囲外の"
        "カメラ値はプログラム側でクランプされる",
        "- bloom_opacity: 0.05-0.22（スキル/スキンVFXが光るショットは0.16前後。"
        "盛りすぎると画面が紫/白に転ぶ）",
        "- shake: 0.0-1.5（キル時の滑らかな減衰振動。過剰にしない）",
        "- flash_brightness: 0.05-0.20（白飛び禁止）",
        "- saturation: 0.95-1.15、contrast: 0.98-1.12。"
        "色味はあなたが決める。紫一色に染めない（山場の1色転びだけ）",
        "- speed_ramp_fast: 1.00-1.12（早送りにしない）",
        "- skillshot_color: 物理=gold/orange、魔法=violet/cyan、炎=red",
        "- 文字(text)、色収差(rgbashift)、ビネット(vignette)、"
        "フィルムグレイン(grain)は禁止。出力JSONに含めない",
        "- 全フィールド必須。1つでも欠けると訂正再質問の後、"
        "撮影停止になる。プログラム側のデフォルト演出は存在しない",
        "- camera_presetを3ショット連続で同じにしない。局面ごとに"
        "寄り/引き/回り込み/クレーンを使い分ける",
        "- beat_effect: 音ハメ演出（none/camera_pulse="
        "ビートでカメラが弾む/effect_pulse=スキル・スキン光が"
        "ビートで脈打つ/both）。盛り上がりはbothで派手に、"
        "静かな所はnone。キルはダウンビートに置く",
        "- viewpoint_sequence: 1ショット内で見せる視点の順序"
        "（プリセット名1〜3個）。回り込み→寄り、引き→俯瞰など"
        "局面で変える。kill_effect: キル瞬間の強調"
        "（flash/ca_pulse/bloom_burst/zoom_punch/none）を"
        "ショットごとに変える。skillshot_colorも全ショット"
        "同じ色にしない",
        FIX218_GUIDANCE,
        "- cinema_bar_fraction: 上下黒帯の割合 0〜0.15（0=黒帯なし。"
        "画を大きく見せたい通常キルは小さく、映画的に締めたい"
        "フィナーレだけ大きく）",
    ]
    return "\n".join(l for l in lines if l)


def _loads_ai_json(text):
    """Parse AI JSON, repairing the measured failure shapes.

    montage_7: AI-MASTER died with JSONDecodeError at char 4489
    (malformed/truncated long plan) and the whole montage fell
    back to rules.  Repair: strip fences, take the outermost
    {...}, drop trailing commas, and close truncated
    strings/brackets.  Raises ValueError if still unusable.
    """
    t = str(text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:].strip()
    start = t.find("{")
    if start < 0:
        raise ValueError("AI response has no JSON object")
    t = t[start:]
    # fix224: missing-comma shapes (montage_57 shot-002
    # "Expecting ',' delimiter" at char 2222 even at
    # num_predict=1000) and incomplete trailing key/value.
    _comma_fixed = re.sub(r"}\s*{", "},{", t)
    _comma_fixed = re.sub(
        r'([0-9"}\]])\s*("[A-Za-z_][A-Za-z0-9_]*"\s*:)',
        r"\1,\2", _comma_fixed)
    for cand in (t, re.sub(r",\s*([}\]])", r"\1", t),
                 _comma_fixed,
                 re.sub(r",\s*([}\]])", r"\1",
                        _comma_fixed)):
        try:
            return json.loads(cand)
        except ValueError:
            pass
        try:
            # fix111: extra data after first object (measured)
            obj, _ = json.JSONDecoder().raw_decode(cand)
            return obj
        except ValueError:
            pass
    # Truncated: walk once, tracking string/escape, then close.
    stack, in_str, esc = [], False, False
    for ch in t:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
    cand = t.rstrip()
    if in_str:
        cand += '"'
    cand = re.sub(r",\s*$", "", cand)
    cand = re.sub(r':\s*$', ': null', cand)
    # fix224: drop a trailing incomplete "key" with no value
    cand = re.sub(r',\s*"[^"]*"?\s*$', "", cand)
    cand += "".join("}" if c == "{" else "]"
                    for c in reversed(stack))
    cand = re.sub(r",\s*([}\]])", r"\1", cand)
    obj = json.loads(cand)
    print("  [JSON-REPAIR] truncated AI JSON repaired "
          f"(chars={len(t)} stack_depth={len(stack)})",
          flush=True)
    return obj


_LAST_OLLAMA_STATS = {}


def _post_ollama(payload, url, timeout):
    """fix104: /api/chat + 空think prefill + streaming。

    montage_6 の連鎖timeout真因: stream=False + urlopen timeout
    はクライアントが諦めるだけで Ollama 側の生成は続き、次の
    AI director / critic 呼び出しがキュー待ちで全部 timeout
    した。streaming で読み、deadline 超過時は接続を閉じて
    サーバー側生成も止める。qwen3 は think:false を無視する
    個体があるため critic (fix103) と同じ prefill を使う。
    """
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError(f"invalid Ollama URL: {url!r}")
    timeout = max(1.0, min(3600.0, _finite(timeout, AI_TIMEOUT)))
    payload = dict(payload)
    payload["stream"] = True
    req = urllib.request.Request(
        f"{url}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    import time as _time
    deadline = _time.monotonic() + timeout
    chunks, total = [], 0
    _stats = {}
    # socket timeout は残り時間に合わせ、deadline で確実に切る
    with urllib.request.urlopen(req, timeout=timeout) as r:
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"AI timeout after {timeout:.0f}s "
                    "(stream closed, server generation cancelled)")
            try:
                r.fp.raw._sock.settimeout(max(1.0, remaining))
            except Exception as _exc:
                _except_log("ollama_socket_settimeout", _exc,
                            once=True)
            if not hasattr(r, "readline"):
                raw = r.read()
                body = json.loads(raw) if raw else {}
                msg = (body.get("message") or {}) if isinstance(
                    body, dict) else {}
                chunks.append(msg.get("content")
                              or body.get("response") or "")
                if isinstance(body, dict):
                    _stats = body
                break
            line = r.readline(1_000_001)
            if not line:
                break
            total += len(line)
            if total > 4_000_000:
                raise ValueError("ollama response too large")
            try:
                body = json.loads(line)
            except ValueError as _exc:
                _except_log("ollama_stream_line_parse", _exc,
                            once=True)
                continue
            if not isinstance(body, dict):
                continue
            msg = body.get("message") or {}
            piece = msg.get("content") or body.get("response") or ""
            if isinstance(piece, str):
                chunks.append(piece)
            if body.get("done"):
                _stats = body
                break
    # fix156: log Ollama's own timing counters (were
    # discarded).  prompt_eval vs eval splits prefill and
    # decode exactly; montage_34 ai_master 488s could only
    # be inferred.  Durations are nanoseconds.
    global _LAST_OLLAMA_STATS
    _LAST_OLLAMA_STATS = {
        k: _stats.get(k) for k in (
            "prompt_eval_count", "prompt_eval_duration",
            "eval_count", "eval_duration", "load_duration",
            "total_duration")}
    try:
        print(
            "  [OLLAMA] "
            f"prompt_eval_count={_stats.get('prompt_eval_count')} "
            "prompt_eval_s="
            f"{(_stats.get('prompt_eval_duration') or 0) / 1e9:.2f} "
            f"eval_count={_stats.get('eval_count')} "
            f"eval_s={(_stats.get('eval_duration') or 0) / 1e9:.2f} "
            f"load_s={(_stats.get('load_duration') or 0) / 1e9:.2f} "
            f"total_s={(_stats.get('total_duration') or 0) / 1e9:.2f}",
            flush=True)
    except Exception:
        pass
    response = "".join(chunks).strip()
    if not response:
        raise ValueError("ollama response is empty/not text")
    return _loads_ai_json(response)


def _ollama_payload(prompt, model):
    """Build the one-shot director request.

    keep_alive=0 makes Ollama unload the model as soon as the response is
    complete.  The GTX 1070 Ti has 8GB, so the director must not stay
    resident while the renderer and then the VLM critic run.  think=false
    is mandatory for qwen3 models (otherwise the JSON answer can be empty).
    """
    model = str(model or AI_MODEL)
    messages = [{"role": "user", "content": "/no_think\n" + str(prompt)}]
    if "qwen3" in model.lower():
        # fix104: 空think prefill (critic fix103 と同じ)。thinking
        # に生成枠を食われて空応答/timeout になるのを防ぐ。
        messages.append({"role": "assistant",
                         "content": "<think>\n\n</think>\n\n"})
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,  # _post_ollama がstreaming化する
        "format": "json",
        "keep_alive": 0,
        # fix104: predict 2600 は長すぎて45秒timeoutの主因。
        # 5ショット分の演出JSONは1600で足りる。
        # fix130: per-shot prompt grew to ~14806 chars (usage table +
        # described catalog); 8192 ctx would truncate it.
        "options": {"temperature": 0.3, "num_predict": 1600,
                    "num_ctx": 16384},
    }
    if "qwen3" in model.lower():
        payload["think"] = False
    return payload


def _ask_ollama(prompt, model, url, timeout, num_predict=None,
                keep_alive=None, temperature=None):
    model = str(model or AI_MODEL)
    url = str(url or OLLAMA_URL).rstrip("/")
    payload = _ollama_payload(prompt, model)
    if keep_alive is not None:
        # fix112: split inference (1 global + N per-shot) must not
        # reload the model every call; caller unloads at the end.
        payload["keep_alive"] = keep_alive
    if num_predict:
        payload["options"] = dict(payload.get("options") or {},
                                  num_predict=int(num_predict))
    if temperature is not None:
        # fix114: diversity correction retry samples hotter;
        # the choice itself remains the AI's.
        payload["options"] = dict(payload.get("options") or {},
                                  temperature=float(temperature))
    # All local model calls share one lock.  The pipeline is sequential
    # already, but this also protects direct/parallel callers from asking
    # Ollama to load the director and critic models at the same time.
    with MODEL_LOCK:
        try:
            return _post_ollama(payload, url, timeout)
        except urllib.error.HTTPError as e:
            if e.code == 400 and ("think" in payload or "format" in payload):
                # qwen3-janetto-text-v2 は /api/chat + format=json で
                # Ollama が sampler 初期化に失敗し HTTP400 を返す実測
                # (2026-12-19)。think -> format の順に外して再試行する。
                payload.pop("think", None)
                try:
                    return _post_ollama(payload, url, timeout)
                except urllib.error.HTTPError as e2:
                    if e2.code == 400 and "format" in payload:
                        payload.pop("format", None)
                        return _post_ollama(payload, url, timeout)
                    raise
            if e.code >= 500:
                # fix101実測: 長いマスタープロンプトでOllamaが
                # HTTP500を返すことがある。予測枠を絞って1回だけ
                # 再試行し、それでも駄目ならルールfallback。
                payload["options"] = {
                    "temperature": 0.3, "num_predict": 900,
                    "num_ctx": 12288}
                return _post_ollama(payload, url, timeout)
            raise


def director_choose_reselect_techniques(shot, adjustments,
                                        candidates, cfg=None,
                                        progress=print):
    """fix145: director (text AI) re-chooses techniques from the
    critic's abstract adjustments.

    The critic no longer picks technique ids (montage_30/31:
    forced beat_pulse, then chromatic/freeze mass-addition).
    It returns abstract adjustments only; which technique ids
    realise them is the director's decision, made after the
    critic VLM has been unloaded (never both models resident).
    Returns the raw AI answer dict; validation is the caller's.
    Raises on inference failure (caller keeps the original)."""
    cfg = cfg if isinstance(cfg, dict) else {}
    current = [t for t in (shot.get("ai_techniques") or [])
               if isinstance(t, str)]
    cand_lines = "\n".join(
        f"- {c.get('id')} ({c.get('system')}): "
        f"{c.get('description')}"
        for c in (candidates or []) if isinstance(c, dict))
    prompt = (
        "あなたはLoLモンタージュの演出家（director）です。"
        "批評AI（critic）がこのショットに抽象的な調整指示を"
        "出しました。技法idの選択はあなたの仕事です。\n"
        f"- shot: {shot.get('shot_id')} "
        f"tier={shot.get('ai_tier')} "
        f"skillshot={bool(shot.get('skillshot'))}\n"
        f"- 現在のtechniques: {current}\n"
        f"- criticの抽象adjustment: {list(adjustments or [])}\n"
        "- 候補（この中から1-2個だけ選ぶ。現在の系統と違う"
        "系統を優先）:\n"
        f"{cand_lines or '- (候補なし)'}\n"
        "- 色収差系（chromatic）を安易に選ばないこと。"
        "同じ系統を連続ショットで繰り返さないこと。\n"
        "JSONのみ: {\"techniques\": [候補id 1-2個], "
        "\"removed_techniques\": [外す現在id 最大2個], "
        "\"reason\": \"日本語で理由\"}")
    model = cfg.get("ai_model") or AI_MODEL
    url = cfg.get("ollama_url") or OLLAMA_URL
    timeout = cfg.get("ai_timeout") or AI_TIMEOUT
    answer = _ask_ollama(prompt, model, url, timeout,
                         num_predict=400, temperature=0.6)
    progress(
        f"  [DIRECTOR-RESELECT] {shot.get('shot_id')} "
        f"adjustments={list(adjustments or [])} "
        f"answer={str(answer)[:300]}")
    return answer


def _apply_skill_speed_techniques(shot, techniques):
    """fix127: fx_skill_slow / fx_time_dilation execution.

    Splits the existing AI speed-ramp segments so a deep-slow
    window lands on the skill cast (fx_skill_slow: 0.50x for
    +-0.30s around pre_kill-1.5s, the fix125 cast approx) or
    on the kill itself (fx_time_dilation: 0.50x for +-0.20s,
    deeper than the usual AI kill slow so it still bites).
    The AI chose the technique; window/speed are execution
    constants inside the standing 0.50 floor.  Segment total
    coverage is preserved (contiguous split), so duration
    handling downstream is unchanged.  Returns True when a
    segment was actually split/slowed."""
    tech = set(techniques or [])
    windows = []
    pre = shot.get("pre_kill_seconds")
    if not _is_number(pre):
        pre = shot.get("pre_duration")
    if not _is_number(pre):
        return False
    pre = float(pre)
    if "fx_skill_slow" in tech:
        center = max(0.0, pre - 1.5)
        windows.append((center - 0.30, center + 0.30, 0.50))
    if "fx_time_dilation" in tech:
        windows.append((pre - 0.20, pre + 0.20, 0.50))
    if "hit_stop" in tech or "spd_hit_stop" in tech:
        # fix130: hit-stop executes as a deep-slow window on
        # the kill (0.50 floor), like time dilation but tighter
        windows.append((pre - 0.12, pre + 0.12, 0.50))
    if not windows:
        return False
    ramp = shot.get("speed_ramp")
    segs = ramp.get("segments") if isinstance(ramp, dict) \
        else None
    if not isinstance(segs, list) or not segs:
        return False
    changed = False
    for w0, w1, speed in windows:
        out = []
        for seg in segs:
            if not isinstance(seg, dict) \
                    or not _is_number(seg.get("start")) \
                    or not _is_number(seg.get("end")):
                out.append(seg)
                continue
            s, e = float(seg["start"]), float(seg["end"])
            cur = seg.get("speed")
            cur = float(cur) if _is_number(cur) else 1.0
            lo, hi = max(s, w0), min(e, w1)
            if hi - lo < 0.05 or cur <= speed:
                out.append(seg)
                continue
            changed = True
            if lo - s >= 0.01:
                out.append({"start": round(s, 3),
                            "end": round(lo, 3),
                            "speed": cur})
            out.append({"start": round(max(s, lo), 3),
                        "end": round(min(e, hi), 3),
                        "speed": speed})
            if e - hi >= 0.01:
                out.append({"start": round(hi, 3),
                            "end": round(e, 3),
                            "speed": cur})
        segs = out
    if changed:
        ramp["segments"] = segs
    return changed


def _apply_technique_field_effects(shot, techniques, ai=None):
    """fix130 execute-ify label ids via consumed shot fields.

    Naming a technique is the AI's decision; this only gives
    that name its documented execution (preset / transition /
    LUT / speed / colour / beat / shake / audio fields that
    filming and render already read).  First camera-preset,
    transition and LUT technique wins, mirroring kill-effect
    precedence.  Returns the shot fields actually set."""
    tech = [t for t in (techniques or [])
            if t in VALID_TECHNIQUES]
    applied = []

    def _set(field, value):
        if shot.get(field) != value:
            # fix222: record from/to, never silent overwrite
            shot.setdefault(
                "ai_technique_field_changes", []).append(
                {"field": field, "from": shot.get(field),
                 "to": value, "by": "technique"})
            shot[field] = value
            if field not in applied:
                applied.append(field)

    def _floor(field, value, lo, hi):
        cur = shot.get(field)
        cur = float(cur) if _is_number(cur) else value
        _set(field, round(max(lo, min(hi, max(cur, value))), 3))

    def _ceil(field, value, lo, hi):
        cur = shot.get(field)
        cur = float(cur) if _is_number(cur) else value
        _set(field, round(max(lo, min(hi, min(cur, value))), 3))

    for t in tech:
        if t in TECHNIQUE_CAMERA_PRESET:
            _set("ai_camera_preset", TECHNIQUE_CAMERA_PRESET[t])
            if isinstance(shot.get("camera"), dict):
                shot["camera"]["style"] = \
                    TECHNIQUE_CAMERA_PRESET[t]
            break
    for t in tech:
        if t in TECHNIQUE_TRANSITION:
            _set("ai_transition", TECHNIQUE_TRANSITION[t])
            break
    for t in tech:
        if t in TECHNIQUE_LUT:
            _set("ai_lut", TECHNIQUE_LUT[t])
            break
    if "tr_cut" in tech:
        _set("ai_transition_seconds", 0.01)
    # viewpoint / passes / height
    if "cam_orbit_sweep" in tech or "cam_whip_pan" in tech:
        _set("ai_viewpoint_sequence",
             ["orbit_left", "orbit_right"])
    if "cam_orbit_reverse" in tech:
        _set("ai_viewpoint_sequence",
             ["orbit_right", "orbit_left"])
    # fix210: viewpoint_switch / capture_passes techniques do
    # NOT invent a second viewpoint/pass; the AI's stated
    # viewpoint_sequence / capture_passes execute as-is
    # (pass count = AI plan count, never program-added).
    if "height_rising" in tech or "cam_crane_up" in tech:
        _set("ai_height_transition", "rising")
    if "height_falling" in tech or "cam_crane_down" in tech:
        _set("ai_height_transition", "falling")
    # camera framing modifiers (fix130 kill-moment camera:
    # filming moves via preset/pitch/distance/viewpoint,
    # editing moves via punch/shake; render also executes
    # ai_camera_kill_moment directly in both paths)
    if "low_angle" in tech or "low_hero" in tech \
            or "cam_crane_down" in tech \
            or "cam_tilt_up" in tech:
        _ceil("ai_camera_pitch_deg", 35.0,
              PITCH_MIN_DEG, PITCH_MAX_DEG)
    if "high_crane" in tech or "high_crane_cam" in tech \
            or "crane_cam" in tech or "cam_crane_up" in tech \
            or "cam_tilt_down" in tech:
        _floor("ai_camera_pitch_deg", 50.0,
               PITCH_MIN_DEG, PITCH_MAX_DEG)
    if "close_quarter_cam" in tech or "close_cam" in tech:
        _ceil("ai_camera_distance_mult", 1.0, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
    if "wide_establish" in tech or "wide_cam" in tech \
            or "wide_establish_cam" in tech \
            or "cam_pull_back_fast" in tech \
            or "cam_pull_back_slow" in tech \
            or "cam_fov_wide" in tech:
        _floor("ai_camera_distance_mult", 1.2, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
    if "cam_push_quick" in tech or "cam_push_in_fast" in tech:
        _floor("ai_punch", 0.18, 0.04, 0.30)
        _ceil("ai_camera_distance_mult", 1.05, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
    if "cam_push_in_slow" in tech:
        _floor("ai_punch", 0.08, 0.04, 0.30)
        _ceil("ai_camera_distance_mult", 1.15, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
    if "cam_push_in_after_kill" in tech:
        _floor("ai_punch", 0.14, 0.04, 0.30)
    if "punch_in" in tech:
        _floor("ai_punch", 0.18, 0.04, 0.30)
    if "cam_dolly_zoom" in tech:
        _floor("ai_punch", 0.18, 0.04, 0.30)
        _floor("ai_camera_distance_mult", 1.15, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
    if "cam_fov_narrow" in tech:
        _floor("ai_punch", 0.14, 0.04, 0.30)
    if "cam_fov_wide" in tech:
        _ceil("ai_punch", 0.06, 0.0, 0.30)
    if "cam_orbit_accel" in tech:
        _floor("ai_camera_yaw_offset_deg", 15.0, -30.0, 30.0)
    if "cam_hold_angle" in tech:
        _set("ai_camera_hold_angle", True)
    if "cam_subject_size" in tech:
        _ceil("ai_camera_distance_mult", 1.0, DISTANCE_MULT_RANGE[0],
               DISTANCE_MULT_RANGE[1])
        _set("ai_subject_size_technique", True)
    if "cam_follow_lag" in tech:
        _set("ai_camera_follow_offset", -1.0)
    if "cam_follow_lead" in tech:
        _set("ai_camera_follow_offset", 1.0)
    if "cam_hold_still" in tech:
        # intentional still: no shake, minimal punch
        _set("ai_shake", 0.0)
        _ceil("ai_punch", 0.04, 0.0, 0.30)
    if "cam_decisive_hold" in tech:
        # fix131 decisive frame held 0.5-1.5s: still camera,
        # no shake/punch; render also suppresses shake ids.
        _set("ai_decisive_hold_seconds", 1.0)
        _set("ai_camera_hold_angle", True)
        _set("ai_shake", 0.0)
        _ceil("ai_punch", 0.04, 0.0, 0.30)
    # speed
    ramp = shot.get("speed_ramp")
    segs = ramp.get("segments") if isinstance(ramp, dict) \
        else None
    if tech and any(t in tech for t in (
            "speed_ramp_fast", "speed_up", "spd_ramp_up")):
        _floor("ai_speed_fast", 1.10, SPEED_FAST_RANGE[0],
               SPEED_FAST_RANGE[1])
        if isinstance(segs, list) and segs \
                and isinstance(segs[0], dict):
            segs[0]["speed"] = shot["ai_speed_fast"]
            if "speed_ramp" not in applied:
                applied.append("speed_ramp")
    slow_cap = None
    if "spd_slow_kill" in tech:
        slow_cap = 0.60
    elif "slow_motion" in tech or "speed_ramp_slow" in tech:
        slow_cap = 0.65
    elif "spd_ramp_down" in tech:
        slow_cap = 0.70
    if slow_cap is not None:
        cur = shot.get("ai_speed_slow")
        cur = float(cur) if _is_number(cur) else slow_cap
        _set("ai_speed_slow", round(min(cur, slow_cap), 3))
        if isinstance(segs, list) and len(segs) >= 2 \
                and isinstance(segs[1], dict):
            segs[1]["speed"] = shot["ai_speed_slow"]
            if "speed_ramp" not in applied:
                applied.append("speed_ramp")
    # colour / light / beat / skill emphasis
    if "saturation_boost" in tech:
        _floor("ai_saturation", 1.20, SATURATION_APPLY_RANGE[0],
               SATURATION_APPLY_RANGE[1])
    if "contrast_boost" in tech:
        _floor("ai_contrast", 1.18, CONTRAST_RANGE[0],
               CONTRAST_RANGE[1])
    if "cinema_bars" in tech:
        _floor("ai_cinema_bar_fraction", 0.10, 0.0,
               CINEMA_BAR_MAX)
    if "beat_pulse" in tech or "beat_pulse_fx" in tech:
        _set("ai_beat_effect", "both")
    if "skillshot_emphasis" in tech:
        _floor("ai_skillshot_emphasis", 0.80, 0.0, 1.0)
    if "skill_glow" in tech:
        _floor("ai_skillshot_emphasis", 0.70, 0.0, 1.0)
        _floor("ai_bloom_opacity", 0.20, 0.0, BLOOM_CAP)
    if "motion_blur_fx" in tech or "cam_whip_pan" in tech:
        if shot.get("ai_motion_blur") in (None, "none", "low"):
            _set("ai_motion_blur", "medium")
    # shake kinds execute in render; the numeric shake field
    # is floored by intensity so the old path also moves
    # (hold_still above already zeroed it and conflicts with
    # shake ids at validation, so no fight here).
    intensity = shot.get("ai_shake_intensity", "medium")
    shake_floor = {"weak": 0.35, "medium": 0.70,
                   "strong": 1.10}.get(intensity, 0.70)
    if any(t in tech for t in SHAKE_TECHNIQUES) \
            or "shake" in tech or "shake_fx" in tech:
        _floor("ai_shake", shake_floor, 0.0, SHAKE_CAP)
    # audio techniques -> per-shot direction fields; the
    # consumed global output_plan merge is
    # _merge_audio_techniques_into_output_plan.
    # fix210: ducking/fade techniques are excluded and never
    # executed, even if an old cached plan names them.
    _set("ai_sfx_ducking", "none")
    _set("ai_fade_in_seconds", 0.0)
    _set("ai_fade_out_seconds", 0.0)
    if "aud_beat_pulse" in tech:
        _floor("ai_beat_pulse", 0.70, 0.0, 1.0)
    if "bgm_balance" in tech:
        # fix210: balance by lowering BGM only; game audio is
        # never amplified (cap at unity, attenuation only).
        _ceil("ai_bgm_volume", 0.65, BGM_VOLUME_RANGE[0],
              BGM_VOLUME_RANGE[1])
        _ceil("ai_game_volume", 1.0, GAME_VOLUME_RANGE[0],
              GAME_VOLUME_RANGE[1])
    return applied


def _merge_audio_techniques_into_output_plan(output, rows):
    """fix130 aud_* execution through the consumed global
    output_plan (sfx_ducking sidechain, fades, volumes,
    beat_pulse in one_click).  Technique choice is the AI's;
    floors only, never lowers an AI output_plan value."""
    out = dict(output) if isinstance(output, dict) else {}
    tech = set()
    for row in rows or []:
        if isinstance(row, dict):
            tech |= set(_row_techniques(row))
    # fix210: ducking/fades prohibited -- forced off whatever an
    # old plan/technique says.  Balance lowers BGM only; game
    # volume is capped at unity (never amplified).
    out["sfx_ducking"] = "none"
    out["fade_in_seconds"] = 0.0
    out["fade_out_seconds"] = 0.0
    if "aud_beat_pulse" in tech:
        out["beat_pulse"] = max(
            _finite(out.get("beat_pulse"), 0.0), 0.70)
    if "bgm_balance" in tech:
        if _is_number(out.get("bgm_volume")):
            out["bgm_volume"] = min(out["bgm_volume"], 0.65)
    if _is_number(out.get("game_volume")):
        out["game_volume"] = min(float(out["game_volume"]), 1.0)
    return out


def _validate_and_apply(shot_plan, ai_result):
    if not isinstance(shot_plan, dict):
        return shot_plan
    if not isinstance(ai_result, dict):
        ai_result = {}
    try:
        from .camera_presets import CAMERA_PRESETS
        valid_presets = set(CAMERA_PRESETS.keys())
    except ImportError as _exc:
        _except_log("validate_preset_import", _exc,
                    once=True)
        valid_presets = set()
    ai_shots = ai_result.get("shots")
    by_id = {row.get("shot_id"): row
             for row in (ai_shots if isinstance(ai_shots, list)
                         else [])
             if isinstance(row, dict)
             and isinstance(row.get("shot_id"), (str, int))}
    applied, skipped = 0, 0
    banned_fields = set()
    plan_shots = shot_plan.get("shots")
    for shot in (plan_shots if isinstance(plan_shots, list)
                 else []):
        if not isinstance(shot, dict) or "shot_id" not in shot:
            skipped += 1
            continue
        try:
            ai = by_id.get(shot["shot_id"])
        except TypeError:  # unhashable shot_id
            ai = None
        if not ai:
            skipped += 1
            continue
        if ai.get("tier") in VALID_TIERS:
            shot["ai_tier"] = ai["tier"]
            applied += 1
        if ai.get("lut") in VALID_LUTS:
            shot["ai_lut"] = ai["lut"]
            applied += 1
        preset = ai.get("camera_preset")
        if isinstance(preset, str) and preset in valid_presets:
            shot["ai_camera_preset"] = preset
            if isinstance(shot.get("camera"), dict):
                shot["camera"]["style"] = preset
            applied += 1
        elif ai.get("camera_style") in VALID_CAMERA_STYLES:
            mapped = _STYLE_TO_PRESET.get(ai["camera_style"])
            if mapped:
                shot["ai_camera_preset"] = mapped
                if isinstance(shot.get("camera"), dict):
                    shot["camera"]["style"] = mapped
                applied += 1
        cd = ai.get("camera_distance_mult")
        if _is_number(cd):
            shot["ai_camera_distance_mult"] = round(
                max(DISTANCE_MULT_RANGE[0],
                    min(DISTANCE_MULT_RANGE[1], cd)), 3)
            applied += 1
        # fix98 AI camera: angle / pitch / tracking target, clamped
        yaw_off = ai.get("camera_yaw_offset_deg")
        if _is_number(yaw_off):
            shot["ai_camera_yaw_offset_deg"] = round(
                max(-30.0, min(30.0, yaw_off)), 2)
            applied += 1
        # fix200: AI-chosen base direction, full 360 coverage.
        base_yaw = ai.get("camera_base_yaw_deg")
        if _is_number(base_yaw):
            shot["ai_camera_base_yaw_deg"] = round(
                max(-180.0, min(180.0, base_yaw)), 2)
            applied += 1
        pitch = ai.get("camera_pitch_deg")
        if _is_number(pitch):
            shot["ai_camera_pitch_deg"] = round(
                max(PITCH_MIN_DEG,
                    min(PITCH_MAX_DEG, pitch)), 2)  # fix115
            applied += 1
        if ai.get("camera_track_target") in VALID_TRACK_TARGETS:
            shot["ai_camera_track_target"] = ai["camera_track_target"]
            applied += 1
        # fix108: AI decides kill-target focus blend; program clamps
        # to sum 1.0 only (no creative hardcoding in the program).
        tf = ai.get("target_focus")
        if isinstance(tf, dict) and _is_number(tf.get("killer")) \
                and _is_number(tf.get("victim")):
            kw = max(0.0, float(tf["killer"]))
            vw = max(0.0, float(tf["victim"]))
            if kw + vw > 0:
                shot["ai_target_focus"] = {
                    "killer": round(kw / (kw + vw), 3),
                    "victim": round(vw / (kw + vw), 3)}
                applied += 1
        fb = ai.get("target_focus_fallback")
        if _valid_target_focus_fallback(fb):
            shot["ai_target_focus_fallback"] = fb
            applied += 1
        ps = ai.get("punch_strength")
        if _is_number(ps):
            shot["ai_punch"] = round(max(0.04, min(0.30, ps)), 3)
            applied += 1
        if ai.get("transition_in") in VALID_TRANSITIONS:
            shot["ai_transition"] = ai["transition_in"]
            applied += 1
        slow = ai.get("speed_ramp_slow")
        if _is_number(slow):
            slow = max(SPEED_SLOW_RANGE[0],
                       min(SPEED_SLOW_RANGE[1], slow))
            ramp = shot.get("speed_ramp")
            if not isinstance(ramp, dict):
                ramp = {}
                shot["speed_ramp"] = ramp
            segs = ramp.get("segments")
            if not isinstance(segs, list):
                segs = []
                ramp["segments"] = segs
            if len(segs) >= 2 and isinstance(segs[1], dict):
                segs[1]["speed"] = round(slow, 3)
                applied += 1
        # Banned effects are ignored even when an old prompt/cache or a
        # creative model still emits them.  They must never reach render.
        banned_fields.update(
            key for key in ("text", "rgbashift", "vignette", "grain")
            if key in ai)
        sc = ai.get("skillshot_color")
        if sc in VALID_SS_COLORS:
            shot["ai_skillshot_color"] = sc
            applied += 1
        bo = ai.get("bloom_opacity")
        if _is_number(bo):
            shot["ai_bloom_opacity"] = round(
                max(0.0, min(BLOOM_CAP, bo)), 3)
            applied += 1
        sh = ai.get("shake")
        if _is_number(sh):
            shot["ai_shake"] = round(max(0.0, min(SHAKE_CAP, sh)), 2)
            applied += 1
        fb = ai.get("flash_brightness")
        if _is_number(fb):
            shot["ai_flash_brightness"] = round(
                max(0.0, min(FLASH_CAP, fb)), 3)
            applied += 1
        # fix99: colour / speed / skillshot emphasis are AI calls too.
        sat = ai.get("saturation")
        if _is_number(sat):
            shot["ai_saturation"] = round(
                max(SATURATION_APPLY_RANGE[0],
                    min(SATURATION_APPLY_RANGE[1], sat)), 3)
            # render caps at 1.35 (anti-purple)
            applied += 1
        con = ai.get("contrast")
        if _is_number(con):
            shot["ai_contrast"] = round(
                max(CONTRAST_RANGE[0],
                    min(CONTRAST_RANGE[1], con)), 3)
            applied += 1
        fast = ai.get("speed_ramp_fast")
        if _is_number(fast):
            fast = round(max(SPEED_FAST_RANGE[0],
                             min(SPEED_FAST_RANGE[1], fast)), 3)
            shot["ai_speed_fast"] = fast
            ramp = shot.get("speed_ramp")
            segs = ramp.get("segments") if isinstance(ramp, dict) else None
            if isinstance(segs, list) and segs and isinstance(segs[0], dict) \
                    and _finite(segs[0].get("speed"), 1.0) >= 1.0:
                segs[0]["speed"] = fast
            applied += 1
        if ai.get("skillshot_timing") in VALID_SS_TIMINGS:
            shot["ai_skillshot_timing"] = ai["skillshot_timing"]
            applied += 1
        # fix215: AI effect-only enhancement decision.
        for _ef, _lo, _hi in (
                ("effect_enhance_strength", 0.0, 1.0),
                ("effect_enhance_window_before", 0.05, 0.40),
                ("effect_enhance_window_after", 0.10, 0.60)):
            if _is_number(ai.get(_ef)):
                shot["ai_" + _ef] = round(
                    max(_lo, min(_hi, float(ai[_ef]))), 3)
                applied += 1
        emph = ai.get("skillshot_emphasis")
        if _is_number(emph):
            emph = round(max(0.0, min(1.0, emph)), 3)
            shot["ai_skillshot_emphasis"] = emph
            # fix110: saturation/bloom are separate AI fields
            # (required); never derive them in the program.
            applied += 1
        _vp = ai.get("viewpoint_sequence")
        if isinstance(_vp, list) and 1 <= len(_vp) <= 3 and all(
                isinstance(v, str) and v in valid_presets
                for v in _vp):
            shot["ai_viewpoint_sequence"] = list(_vp)
            applied += 1
        if ai.get("kill_effect") in VALID_KILL_EFFECTS:
            shot["ai_kill_effect"] = ai["kill_effect"]
            applied += 1
        if ai.get("beat_effect") in VALID_BEAT_EFFECTS:
            shot["ai_beat_effect"] = ai["beat_effect"]
            applied += 1
        # fix233: free/preset_sequence with missing or
        # invalid keyframes/segments is warn-accepted at
        # validation; executing it would raise in
        # generate_free_keys/generate_segment_keys.  Drop
        # only that declaration and execute the AI's own
        # camera_preset (mode=preset); no program choice.
        _kf233 = ai.get("camera_keyframes")
        _kf_ok233 = (
            isinstance(_kf233, list)
            and 2 <= len(_kf233) <= 8
            and all(isinstance(k, dict)
                    and _is_number(k.get("beat_offset"))
                    and _is_number(k.get("yaw"))
                    and _is_number(k.get("pitch"))
                    and _is_number(k.get("dist"))
                    and k.get("easing") in VALID_EASINGS
                    for k in _kf233))
        _seg233 = ai.get("camera_segments")
        _seg_ok233 = (
            isinstance(_seg233, list)
            and 1 <= len(_seg233) <= 4
            and all(isinstance(s, dict)
                    and _is_number(s.get("beat_start"))
                    and _is_number(s.get("beat_end"))
                    and s["beat_end"] > s["beat_start"]
                    and (not valid_presets
                         or s.get("preset") in valid_presets)
                    and s.get("easing") in VALID_EASINGS
                    for s in _seg233))
        _mode233 = ai.get("camera_mode")
        if _mode233 == "free" and not _kf_ok233:
            shot["ai_camera_keyframes_dropped_invalid"] = True
            _mode233 = "preset"
        if _mode233 == "preset_sequence" and not _seg_ok233:
            shot["ai_camera_segments_dropped_invalid"] = True
            _mode233 = "preset"
        if _mode233 in VALID_CAMERA_MODES:
            shot["ai_camera_mode"] = _mode233
            applied += 1
        if _seg_ok233:
            shot["ai_camera_segments"] = _seg233[:4]
            applied += 1
        if _kf_ok233:
            shot["ai_camera_keyframes"] = _kf233[:8]
            applied += 1
        # fix229: optional AI camera jumps (instant angle/
        # distance/height switch).  Missing/empty = none;
        # normalize/clamp happens at key generation with
        # named drop records, never a validation gate.
        if isinstance(ai.get("camera_jumps"), list):
            shot["ai_camera_jumps"] = ai["camera_jumps"][:3]
            applied += 1
        if ai.get("motion_blur") in VALID_MOTION_BLUR:
            shot["ai_motion_blur"] = ai["motion_blur"]
            applied += 1
        if ai.get("distance_band") in VALID_DISTANCE_BANDS:
            shot["ai_distance_band"] = ai["distance_band"]
            applied += 1
        if ai.get("pitch_band") in VALID_PITCH_BANDS:
            shot["ai_pitch_band"] = ai["pitch_band"]
            applied += 1
        if ai.get("height_transition") in \
                VALID_HEIGHT_TRANSITIONS:
            shot["ai_height_transition"] = \
                ai["height_transition"]
            applied += 1
        # fix130 camera_kill_moment + shake_intensity sync
        _ckm = ai.get("camera_kill_moment")
        if not isinstance(_ckm, dict):
            _ckm = derive_camera_kill_moment(ai)
        if isinstance(_ckm, dict):
            shot["ai_camera_kill_moment"] = {
                "primary_technique":
                    _ckm.get("primary_technique"),
                "secondary_technique":
                    _ckm.get("secondary_technique"),
                "intensity": _ckm.get("intensity")
                if _ckm.get("intensity")
                in VALID_SHAKE_INTENSITIES else "medium",
                "timing": _ckm.get("timing")
                if _ckm.get("timing")
                in VALID_KILL_CAMERA_TIMINGS else "at",
                "_derived": bool(_ckm.get("_derived")),
            }
        shot["ai_shake_intensity"] = (
            shot.get("ai_camera_kill_moment", {}).get(
                "intensity")
            or (ai.get("shake_intensity")
                if ai.get("shake_intensity")
                in VALID_SHAKE_INTENSITIES else "medium"))
        if isinstance(ai.get("techniques"), list):
            shot["ai_neg"] = normalize_neg_list(
                ai.get("neg"), NEG_SHOT_MAX, "neg")[0]
            shot["ai_techniques"] = [
                t for t in ai["techniques"]
                if t in VALID_TECHNIQUES][:6]
            applied += 1
            # fix127: fx_skill_slow / fx_time_dilation are
            # real speed changes, not filter cosmetics: split
            # the ramp segment around the skill/kill moment.
            if _apply_skill_speed_techniques(
                    shot, shot["ai_techniques"]):
                applied += 1
            # fix130: label ids execute via consumed fields;
            # declared vs effective kill effects are recorded
            # on the shot (direction JSON) beside each other.
            _ckm_ids = _row_kill_camera_techniques(ai)
            _fields = _apply_technique_field_effects(
                shot, list(dict.fromkeys(
                    shot["ai_techniques"] + _ckm_ids)), ai)
            if _fields:
                shot["ai_technique_fields"] = _fields
                applied += len(_fields)
            shot["ai_declared_kill_effect"] = ai.get(
                "kill_effect")
            shot["ai_effective_kill_effects"] = \
                effective_kill_effects(
                    shot["ai_techniques"],
                    ai.get("kill_effect"))
            shot["ai_kill_camera_techniques"] = \
                _row_kill_camera_techniques(ai)
        _passes232 = ai.get("capture_passes")
        if isinstance(_passes232, list) and _passes232 \
                and all(isinstance(_p, dict)
                        and _p.get("preset") in valid_presets
                        and _p.get("distance_band")
                        in VALID_DISTANCE_BANDS
                        and _p.get("pitch_band")
                        in VALID_PITCH_BANDS
                        for _p in _passes232[:3]):
            shot["ai_capture_passes"] = _passes232[:3]
            applied += 1
        elif _passes232 is not None:
            # fix232: warn-accepted missing/invalid passes
            # execute as the base pass only; copying an
            # invalid band would raise at filming time.
            shot["ai_capture_passes_dropped_invalid"] = True
        # fix130 composition execution.  An explicit AI
        # occupancy target converts to filming distance and
        # coupled pitch (arithmetic execution of the AI's
        # framing choice; the 25-65 pitch clamp / ground
        # guard wins and is recorded).  A derived occupancy
        # never overrides the AI's own distance/pitch.
        _occ = ai.get("subject_occupancy_target_pct")
        if _is_number(_occ):
            shot["ai_subject_occupancy_target_pct"] = round(
                max(OCCUPANCY_RANGE[0],
                    min(OCCUPANCY_RANGE[1], float(_occ))), 2)
            shot["ai_subject_occupancy_derived"] = bool(
                ai.get("subject_occupancy_derived"))
            applied += 1
            if not ai.get("subject_occupancy_derived"):
                _mult = distance_mult_from_occupancy(_occ)
                if _mult is not None:
                    # fix222: always record from/to (was
                    # only when diff>0.15); occupancy is the
                    # AI framing intent and wins, visibly.
                    shot["ai_occupancy_distance_adjusted"] = {
                        "from_mult": shot.get(
                            "ai_camera_distance_mult"),
                        "to_mult": _mult,
                        "by": "occupancy"}
                    shot["ai_camera_distance_mult"] = _mult
                _coupled = pitch_from_occupancy(_occ)
                if _coupled:
                    shot["ai_pitch_coupled"] = _coupled
                    shot["ai_occupancy_pitch_adjusted"] = {
                        "from_deg": shot.get(
                            "ai_camera_pitch_deg"),
                        "to_deg": _coupled["pitch_deg"],
                        "by": "occupancy"}
                    shot["ai_camera_pitch_deg"] = \
                        _coupled["pitch_deg"]
                    if _coupled["clamp_applied"]:
                        shot["ai_pitch_clamp_log"] = (
                            f"occupancy={_occ}% coupled pitch "
                            f"{_coupled['raw_deg']}deg -> "
                            f"{_coupled['pitch_deg']}deg "
                            "(25-65 clamp / ground guard)")
        if ai.get("emphasis_primary") \
                in VALID_EMPHASIS_PRIMARY:
            shot["ai_emphasis_primary"] = \
                ai["emphasis_primary"]
            shot["ai_emphasis_primary_derived"] = bool(
                ai.get("emphasis_primary_derived"))
            applied += 1
        if ai.get("dominant_color") in VALID_DOMINANT_COLORS:
            shot["ai_dominant_color"] = ai["dominant_color"]
            shot["ai_dominant_color_derived"] = bool(
                ai.get("dominant_color_derived"))
            applied += 1
        # fix218: copy AI mask/zoom/merihari verbatim
        # (range/enum checked by the gate; no clamp here).
        # fix233: an incomplete set is warn-accepted at
        # validation, so it must not reach render as a
        # partial set (the ai_required gates there raise
        # on any missing field).  Drop the whole
        # mask/envelope set and flag it; render then runs
        # without that envelope instead of stopping, and
        # no program default replaces the AI judgment.
        # A complete-but-inconsistent set (e.g. offset vs
        # timing label) still copies and executes as-is.
        def _num_in233(field):
            _lo233, _hi233 = FIX218_NUM_RANGES[field]
            return (_is_number(ai.get(field))
                    and _lo233 <= float(ai[field]) <= _hi233)
        _mask_ok233 = (
            ai.get("transition_mask")
            in VALID_TRANSITION_MASKS
            and _num_in233("transition_mask_seconds")
            and _num_in233("transition_mask_strength"))
        if _mask_ok233:
            shot["ai_transition_mask"] = ai["transition_mask"]
            for _f233 in ("transition_mask_seconds",
                          "transition_mask_strength"):
                shot["ai_" + _f233] = round(
                    float(ai[_f233]), 3)
            applied += 3
        else:
            shot["ai_transition_mask_dropped_incomplete"] = True
        _zoom_num233 = (
            "zoom_endpoint_offset_s", "zoom_peak_pct",
            "merihari_hold_before_s", "merihari_push_seconds",
            "merihari_hold_after_s", "merihari_pull_seconds",
            "merihari_strength")
        _zoom_ok233 = (
            ai.get("zoom_type") in VALID_ZOOM_TYPES
            and ai.get("zoom_endpoint_timing")
            in VALID_ZOOM_ENDPOINT_TIMINGS
            and ai.get("merihari_profile")
            in VALID_MERIHARI_PROFILES
            and all(_num_in233(_f233)
                    for _f233 in _zoom_num233))
        if _zoom_ok233:
            for _f233 in ("zoom_type",
                          "zoom_endpoint_timing",
                          "merihari_profile"):
                shot["ai_" + _f233] = ai[_f233]
            for _f233 in _zoom_num233:
                shot["ai_" + _f233] = round(
                    float(ai[_f233]), 3)
            applied += 3 + len(_zoom_num233)
        else:
            shot["ai_merihari_dropped_incomplete"] = True
            # fix235: warn-accepted missing/invalid numeric
        # or vocabulary presentation fields are recorded
        # as dropped (that effect absent); render passes
        # flagged fields only, unflagged absence still
        # stops named (AI-required unchanged).
        _dropped235 = []
        for _f235, _ai235 in (
                ("flash_brightness", "ai_flash_brightness"),
                ("shake", "ai_shake"),
                ("saturation", "ai_saturation"),
                ("contrast", "ai_contrast"),
                ("bloom_opacity", "ai_bloom_opacity"),
                ("punch_strength", "ai_punch"),
                ("skillshot_emphasis",
                 "ai_skillshot_emphasis")):
            if shot.get(_ai235) is None:
                _dropped235.append(_ai235)
        for _f235, _ai235, _valid235 in (
                ("tier", "ai_tier", VALID_TIERS),
                ("transition_in", "ai_transition",
                 VALID_TRANSITIONS),
                ("skillshot_timing", "ai_skillshot_timing",
                 VALID_SS_TIMINGS),
                ("skillshot_color", "ai_skillshot_color",
                 VALID_SS_COLORS),
                # fix237: lut/motion_blur/beat_effect were
                # warn-accepted (fix224) but render raises
                # on their absence with no dropped escape
                # (montage_59 shot-002 lacked lut +
                # motion_blur too, so fixing filming
                # alone would have fallen at render).
                # Absent = that effect absent, flagged.
                ("lut", "ai_lut", VALID_LUTS),
                ("motion_blur", "ai_motion_blur",
                 VALID_MOTION_BLUR),
                ("beat_effect", "ai_beat_effect",
                 VALID_BEAT_EFFECTS)):
            if ai.get(_f235) not in _valid235:
                _dropped235.append(_ai235)
        # fix237: kill_effect absent/invalid with no
        # technique-mapped effect is the same render-hard
        # hole; flag it dropped (no kill effect fires).
        if not effective_kill_effects(
                shot.get("ai_techniques")
                or ai.get("techniques"),
                ai.get("kill_effect")):
            _dropped235.append("ai_kill_effect")
        if _dropped235:
            shot["ai_presentation_dropped_incomplete"] = \
                sorted(set(_dropped235))
        _profile = clamp_push_profile(ai)
        shot["ai_push_in_rate_pct_per_s"] = \
            _profile["push_in_rate_pct_per_s"]
        shot["ai_push_in_duration_s"] = \
            _profile["push_in_duration_s"]
        shot["ai_push_in_curve"] = _profile["push_in_curve"]
        shot["ai_pull_back_after_push"] = \
            _profile["pull_back_after_push"]
        if _profile["_derived_fields"]:
            shot["ai_push_profile_derived_fields"] = \
                _profile["_derived_fields"]
        if _profile["_clamped_fields"]:
            shot["ai_push_profile_clamped_fields"] = \
                _profile["_clamped_fields"]
        # fix222: AI cinema_bar_fraction reflected
        # (0-0.15, smaller allowed per Aimin); absent
        # legacy rows keep the 65px@1080 default.
        _cbf = ai.get("cinema_bar_fraction")
        shot["ai_cinema_bar_fraction"] = round(
            max(0.0, min(CINEMA_BAR_MAX, float(_cbf))), 6) \
            if _is_number(_cbf) else CINEMA_BAR_DEFAULT
        applied += 1
        if ai.get("reason"):
            reasons = shot.get("ai_reasons")
            if not isinstance(reasons, list):
                reasons = []
                shot["ai_reasons"] = reasons
            reasons.append(str(ai["reason"])[:200])
    # fix110: tier is an AI decision; an all-quiet plan is the
    # AI's call (prompt already forbids it), never rewritten here.
    quiet_fixed = 0
    # fix130 aud_* techniques execute via output_plan fields
    _audio_rows = [{"techniques": sh.get("ai_techniques")}
                   for sh in (plan_shots or [])
                   if isinstance(sh, dict)]
    if any(set(_row_techniques(r)) & {
            "sfx_ducking", "aud_impact_duck", "aud_beat_pulse",
            "fade_in_out", "aud_fade_out_finale",
            "bgm_balance"} for r in _audio_rows):
        shot_plan["ai_output_plan"] = \
            _merge_audio_techniques_into_output_plan(
                shot_plan.get("ai_output_plan"), _audio_rows)
    mood = ai_result.get("mood")
    shot_plan["ai_director"] = {
        "enabled": True,
        "model": AI_MODEL,
        "mood": mood[:64] if isinstance(mood, str) else None,
        "applied_fields": applied,
        "skipped_shots": skipped,
        "banned_fields_ignored": sorted(banned_fields),
        "quiet_all_fixed": quiet_fixed,
    }
    return shot_plan


def apply_ai_director(shot_plan, cfg, progress=print):
    progress = _safe_progress(progress)
    if not isinstance(shot_plan, dict):
        return shot_plan
    if not isinstance(cfg, dict):
        cfg = {}
    if not AI_DIRECTOR_ENABLED:
        progress("  [AI] disabled (MONTAGE_AI_DIRECTOR=0)")
        shot_plan["ai_director"] = {
            "enabled": False, "reason": "env_disabled"}
        return shot_plan
    if not cfg.get("ai_director", True):
        progress("  [AI] disabled (config ai_director=False)")
        shot_plan["ai_director"] = {
            "enabled": False, "reason": "config_disabled"}
        return shot_plan
    try:
        key = _cache_key(shot_plan)
        n_plan = len(shot_plan.get("shots") or [])
        cached = _cache_get(key)  # fix222: dead undefined-name branch removed
        if cached:
            missing = missing_required_ai_fields(
                cached, n_plan,
                allow_derived_camera_kill_moment=True)
            if not missing:
                progress(f"  [AI] cache hit (key={key})")
                return _validate_and_apply(shot_plan, cached)
            progress(
                "  [AI] cache rejected (missing required AI "
                f"fields: {', '.join(missing[:8])}), re-asking AI")
        prompt = _build_prompt(shot_plan)
        progress(f"  [AI] asking {AI_MODEL} at {OLLAMA_URL}...")
        ai_result = _ask_ollama(
            prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
        if not isinstance(ai_result, dict):
            raise ValueError(f"not a dict: {type(ai_result)}")
        missing = missing_required_ai_fields(ai_result, n_plan)
        if missing:
            progress(
                "  [AI] missing required fields "
                f"({', '.join(missing[:8])}), correction retry")
            ai_result = _ask_ollama(
                _correction_prompt(prompt, missing),
                AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
            if not isinstance(ai_result, dict):
                raise ValueError(f"not a dict: {type(ai_result)}")
            missing = missing_required_ai_fields(
                ai_result, n_plan)
            if missing:
                raise ValueError(
                    "AI omitted required fields after retry: "
                    + ", ".join(missing[:12]))
        ai_shots = ai_result.get("shots")
        n = len(ai_shots) if isinstance(ai_shots, list) else 0
        progress(f"  [AI] response ok ({n} shots, "
                 f"mood={ai_result.get('mood')})")
        _cache_set(key, ai_result)
        return _validate_and_apply(shot_plan, ai_result)
    except Exception as exc:
        progress(f"  [AI] FAILED ({type(exc).__name__}: {exc}), "
                 f"AI-required: aborting without creating clips")
        shot_plan["ai_director"] = {
            "enabled": False,
            "model": AI_MODEL,
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "aborted": True,
        }
        raise RuntimeError(
            f"AI director failed ({AI_MODEL}): "
            f"{type(exc).__name__}: {exc}") from exc


# ------------------------------------------------------------------
# fix99: AI master plan.  The AI decides the music segment, the
# kill selection/order and every shot's presentation BEFORE any
# rule-based selection runs.  The program only validates/clamps
# (safe bounds, beat snap, duration range) and executes.
# ------------------------------------------------------------------

def _master_shot_seconds(cfg):
    cfg = cfg if isinstance(cfg, dict) else {}
    pre = _finite(cfg.get("pre_kill_seconds"), 4.0)
    post = _finite(cfg.get("post_kill_seconds"), 1.2)
    return max(1.6, min(12.0, pre + post))


def _master_target_range(cfg, total, n_kills=0):
    cfg = cfg if isinstance(cfg, dict) else {}
    rng = cfg.get("target_duration_seconds")
    lo = hi = None
    if isinstance(rng, (list, tuple)) and len(rng) >= 2:
        lo, hi = _finite(rng[0], 20.0), _finite(rng[1], 40.0)
    if lo is None:
        lo, hi = 20.0, 40.0
    lo, hi = max(5.0, min(lo, hi)), max(5.0, max(lo, hi))
    # fix112 (montage_10: 13 kills -> 5 shots): the fixed 25-50s
    # cap made all-kills impossible (13 x ~4.5s = 58s > 50s).
    # Segment length is the AI's presentation call; the program
    # only widens the allowed window so every kill can fit.
    n = int(n_kills or 0)
    if n > 0:
        hi = max(hi, n * 5.2)
        lo = max(lo, min(hi, n * 3.4))
    if total > 0:
        hi = min(hi, total)
        lo = min(lo, hi)
    return lo, hi


def segment_fill(result):
    """fix112: edit_plan total (minus xfade overlaps) / music
    segment length.  <0.90 = AI segment longer than its shots
    (music left over / shots starved); measured, not guessed."""
    if not isinstance(result, dict):
        return None
    dur = _finite(result.get("music_duration"), 0.0)
    edit = result.get("edit_plan")
    if dur <= 0 or not isinstance(edit, list) or not edit:
        return None
    # fix139: execution caps singleton durations at 7.5s
    # (15s only grouped); fill must use the same caps or
    # segment alignment overshoots the song (probe fill
    # 6.565, music segment starved to 20s for 67.5s shots).
    _groups, _gp, _gd = normalize_shot_groups(
        result.get("shot_groups"), len(edit),
        kill_order=result.get("kill_order"))
    _grouped = set()
    if not _gp:
        for _g in _groups:
            if len(_g["kill_positions"]) > 1:
                _grouped.update(_g["kill_positions"])
    total = 0.0
    for i, row in enumerate(edit):
        if not isinstance(row, dict):
            return None
        d = row.get("shot_duration_seconds")
        if not _is_number(d):
            return None
        total += max(3.2, min(
            15.0 if i in _grouped else 7.5, float(d)))
        _no_xfade = "neg_no_xfade" in normalize_neg_list(
            result.get("neg_profile"), NEG_PROFILE_MAX,
            "neg_profile")[0]
        if i > 0 and not _no_xfade and _is_number(
                row.get("transition_seconds")):
            total -= max(0.0, min(0.15,
                                  float(row["transition_seconds"])))
    return round(total / dur, 3)


# fix217: music climax verification (montage_54: segment may
# not be the climactic part; system could not prove "best").
# Program only measures the AI-chosen segment against the
# measured energy curve; it never chooses/replaces the
# section.  Missing every top peak, or a same-length-window
# mean-energy percentile in the bottom decile, is a named
# re-question to the AI, then WARN-accept of AI judgment
# (diversity/scene-repeat gate type).  A flat/unreliable
# energy curve never triggers it (montage_49/50 constant
# energy_at warning sign: flat material cannot judge).
MUSIC_PEAK_PERCENTILE_MIN = 10.0
MUSIC_ENERGY_FLAT_RANGE = 0.05


def _energy_buckets(curve, total, bucket_s=5.0):
    """(start_s, width_s, mean) grid buckets of the curve."""
    curve = [_finite(v, 0.5) for v in (curve or [])]
    total = max(0.0, _finite(total, 0.0))
    if not curve or total <= 0:
        return []
    period = total / len(curve)
    per = max(1, int(round(bucket_s / max(period, 1e-6))))
    out = []
    for i in range(0, len(curve), per):
        seg = curve[i:i + per]
        out.append((round(i * period, 3),
                    round(len(seg) * period, 3),
                    round(sum(seg) / len(seg), 4)))
    return out


def _top_peak_buckets(buckets, top=5):
    """Top grid buckets that are actually peaks: above the
    median bucket mean (a song with only 4 loud buckets
    must not list a quiet base bucket as a top peak just
    to fill five slots; montage_54 verification would
    then credit a quiet segment with containing a peak).
    Always returns at least the highest bucket."""
    if not buckets:
        return []
    means = sorted(b[2] for b in buckets)
    median = means[len(means) // 2]
    ranked = sorted(buckets, key=lambda b: -b[2])
    picked = [b for b in ranked if b[2] > median][:top]
    return sorted(picked or ranked[:1])


def _top_energy_windows(curve, total, win_s=5.0, top=5):
    """fix217 finer AI material: sliding win_s mean-energy
    windows (0.5s step), top non-overlapping, with centre.
    The 5s grid bucket start can sit up to 5s before the
    actual peak mass; the sliding window locates it."""
    curve = [_finite(v, 0.5) for v in (curve or [])]
    total = max(0.0, _finite(total, 0.0))
    if not curve or total <= 0:
        return []
    period = total / len(curve)
    n = max(1, int(round(win_s / max(period, 1e-6))))
    if n >= len(curve):
        return [{"start_s": 0.0,
                 "centre_s": round(total / 2.0, 2),
                 "mean": round(sum(curve) / len(curve), 3)}]
    prefix = [0.0]
    for v in curve:
        prefix.append(prefix[-1] + v)
    step = max(1, int(round(0.5 / max(period, 1e-6))))
    cand = []
    for i in range(0, len(curve) - n + 1, step):
        cand.append(((prefix[i + n] - prefix[i]) / n, i))
    cand.sort(key=lambda x: (-x[0], x[1]))
    picked = []
    for mean, i in cand:
        start = i * period
        if any(abs(start - q["start_s"]) < win_s
               for q in picked):
            continue
        picked.append({
            "start_s": round(start, 2),
            "centre_s": round(start + n * period / 2.0, 2),
            "mean": round(mean, 3)})
        if len(picked) >= top:
            break
    picked.sort(key=lambda q: q["start_s"])
    return picked


def music_peak_verification(analysis, start, duration,
                            interp=None, edit_plan=None,
                            kill_order_reasons=None):
    """fix217 measured verification of the AI music segment.

    Segment mean/max energy percentile vs ALL same-length
    sliding windows, measured-peak / top-peak containment,
    AI climax vs measured peak delta, climax-role kill vs
    AI climax / measured peak delta.  Measurement only:
    no section is chosen, moved or completed here."""
    analysis = analysis if isinstance(analysis, dict) else {}
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    start = max(0.0, _finite(start, 0.0))
    duration = max(0.0, _finite(duration, 0.0))
    end = start + duration
    curve = [_finite(v, 0.5)
             for v in (analysis.get("energy_curve") or [])]
    interp = interp if isinstance(interp, dict) else {}
    out = {
        "segment_start_s": round(start, 3),
        "segment_end_s": round(end, 3),
        "segment_duration_s": round(duration, 3),
        "segment_mean_energy": None,
        "segment_max_energy": None,
        "energy_percentile": None,
        "energy_max_percentile": None,
        "windows_n": 0,
        "measured_peak_at_s": None,
        "measured_peak_centre_s": None,
        "contains_measured_peak": None,
        "top_peaks_at_s": [],
        "top_peak_centres_s": [],
        "top_peaks_in_segment_s": [],
        "contains_top_peak": None,
        "ai_climax_time_s": (
            round(float(interp["climax_time"]), 3)
            if _is_number(interp.get("climax_time"))
            else None),
        "ai_drop_time_s": (
            round(float(interp["drop_time"]), 3)
            if _is_number(interp.get("drop_time"))
            else None),
        "ai_climax_vs_measured_delta_s": None,
        "climax_kill_position": None,
        "climax_kill_abs_s": None,
        "climax_kill_vs_ai_climax_delta_s": None,
        "climax_kill_vs_measured_delta_s": None,
        "energy_range": None,
        "energy_flat": None,
        "reliable": False,
        "percentile_threshold": MUSIC_PEAK_PERCENTILE_MIN,
    }
    if total <= 0 or duration <= 0 or len(curve) < 10:
        return out
    period = total / len(curve)
    buckets = _energy_buckets(curve, total, 5.0)
    if not buckets:
        return out
    means = [b[2] for b in buckets]
    out["energy_range"] = round(max(means) - min(means), 4)
    out["energy_flat"] = bool(
        out["energy_range"] < MUSIC_ENERGY_FLAT_RANGE)
    peak = max(buckets, key=lambda b: b[2])
    peak_centre = min(total, peak[0] + peak[1] / 2.0)
    out["measured_peak_at_s"] = round(peak[0], 2)
    out["measured_peak_centre_s"] = round(peak_centre, 2)
    out["contains_measured_peak"] = bool(
        start <= peak_centre <= end)
    top_sorted = _top_peak_buckets(buckets)
    out["top_peaks_at_s"] = [round(b[0], 2)
                             for b in top_sorted]
    out["top_peak_centres_s"] = [
        round(min(total, b[0] + b[1] / 2.0), 2)
        for b in top_sorted]
    out["top_peaks_in_segment_s"] = [
        round(b[0], 2) for b in top_sorted
        if start <= min(total, b[0] + b[1] / 2.0) <= end]
    out["contains_top_peak"] = bool(
        out["top_peaks_in_segment_s"])
    # same-length sliding windows (one-sample step)
    n = max(1, min(len(curve),
                   int(round(duration / max(period, 1e-6)))))
    i0 = max(0, min(len(curve) - n,
                    int(round(start / max(period, 1e-6)))))
    seg = curve[i0:i0 + n]
    seg_mean = sum(seg) / len(seg)
    seg_max = max(seg)
    out["segment_mean_energy"] = round(seg_mean, 4)
    out["segment_max_energy"] = round(seg_max, 4)
    prefix = [0.0]
    for v in curve:
        prefix.append(prefix[-1] + v)
    win_means = [(prefix[i + n] - prefix[i]) / n
                 for i in range(len(curve) - n + 1)]
    # window max via monotonic deque would be O(n) too;
    # curve is ~2/s so a bounded scan is fine, but cap the
    # work for pathological lengths by striding windows.
    stride = 1
    while len(win_means) // stride > 20000:
        stride += 1
    sampled = win_means[::stride]
    out["windows_n"] = len(sampled)
    out["energy_percentile"] = round(
        100.0 * sum(1 for w in sampled if w <= seg_mean)
        / max(1, len(sampled)), 2)
    win_maxes = [max(curve[i:i + n])
                 for i in range(0, len(curve) - n + 1,
                                stride)]
    out["energy_max_percentile"] = round(
        100.0 * sum(1 for w in win_maxes if w <= seg_max)
        / max(1, len(win_maxes)), 2)
    out["reliable"] = bool(not out["energy_flat"]
                           and duration < total * 0.98)
    if out["ai_climax_time_s"] is not None:
        out["ai_climax_vs_measured_delta_s"] = round(
            out["ai_climax_time_s"] - peak_centre, 3)
    # climax-role kill output position inside the segment
    reasons = kill_order_reasons         if isinstance(kill_order_reasons, list) else []
    edit = edit_plan if isinstance(edit_plan, list) else []
    climax_positions = [
        i for i, r in enumerate(reasons)
        if isinstance(r, dict) and r.get("role") == "climax"]
    if climax_positions and edit:
        offsets, acc = [], 0.0
        for i, row in enumerate(edit):
            offsets.append(acc)
            if not isinstance(row, dict):
                acc = None
                break
            d = row.get("shot_duration_seconds")
            if not _is_number(d):
                acc = None
                break
            acc += float(d)
            if i + 1 < len(edit) and isinstance(
                    edit[i + 1], dict) and _is_number(
                    edit[i + 1].get("transition_seconds")):
                acc -= max(0.0, min(0.15, float(
                    edit[i + 1]["transition_seconds"])))
        if acc is not None:
            cands = []
            for pos in climax_positions:
                if pos >= len(edit) or not isinstance(
                        edit[pos], dict):
                    continue
                pre = edit[pos].get("pre_kill_seconds")
                if not _is_number(pre):
                    continue
                cands.append((pos, start + offsets[pos]
                              + float(pre)))
            if cands:
                ref = out["ai_climax_time_s"]
                pos, kill_abs = min(
                    cands,
                    key=lambda c: abs(c[1] - ref)
                    if ref is not None else c[0])
                out["climax_kill_position"] = pos
                out["climax_kill_abs_s"] = round(kill_abs, 3)
                if ref is not None:
                    out["climax_kill_vs_ai_climax_delta_s"] = \
                        round(kill_abs - ref, 3)
                out["climax_kill_vs_measured_delta_s"] = round(
                    kill_abs - peak_centre, 3)
    return out


def music_peak_problems(verification):
    """fix217 named re-question problems (diversity type).

    Caller re-questions the AI once with these names, then
    WARN-accepts AI judgment; the program never chooses
    the section itself.  Flat/unreliable material and a
    segment covering ~the whole song never trigger."""
    v = verification if isinstance(verification, dict) else {}
    if not v.get("reliable"):
        return []
    problems = []
    seg = (f"{v.get('segment_start_s')}-"
           f"{v.get('segment_end_s')}s")
    if not v.get("contains_top_peak"):
        problems.append(
            "music_peak_miss:選んだ区間" + seg
            + "が実測エネルギーの上位ピーク"
            + f"{v.get('top_peaks_at_s')}s（中心"
            + f"{v.get('top_peak_centres_s')}s、実測最大"
            + f"{v.get('measured_peak_centre_s')}s）を"
            "1つも含んでいない。盛り上がりを含むよう"
            "music_start/music_durationを見直すか、静かな"
            "区間が意図ならmusic_interpretation.reasonに"
            "その理由を明記して同じ区間を再提示すること"
            "（区間を選ぶのはあなた。プログラムは選ばない）")
    pct = v.get("energy_percentile")
    if _is_number(pct) and pct < MUSIC_PEAK_PERCENTILE_MIN:
        problems.append(
            "music_peak_percentile_low:選んだ区間" + seg
            + f"の平均エネルギーは同尺の全窓の中で"
            + f"{pct}パーセンタイル（下位"
            + f"{MUSIC_PEAK_PERCENTILE_MIN:.0f}%未満、"
            + f"窓数{v.get('windows_n')}）。より盛り上がる"
            "区間へmusic_start/music_durationを見直すか、"
            "静かな区間が意図ならmusic_interpretation."
            "reasonに明記して同じ区間を再提示すること"
            "（プログラムは区間を選ばない）")
    return problems


def music_peak_log_line(verification, shifts=None,
                        attempt=None):
    """fix217 one-line [MUSIC-PEAK] verification log."""
    v = verification if isinstance(verification, dict) else {}
    parts = ["  [MUSIC-PEAK]"]
    if attempt is not None:
        parts.append(f"attempt={attempt}")
    parts += [
        f"segment={v.get('segment_start_s')}-"
        f"{v.get('segment_end_s')}s",
        f"mean_energy={v.get('segment_mean_energy')}",
        f"max_energy={v.get('segment_max_energy')}",
        f"percentile={v.get('energy_percentile')}",
        f"max_percentile={v.get('energy_max_percentile')}",
        f"windows_n={v.get('windows_n')}",
        f"measured_peak_at={v.get('measured_peak_at_s')}",
        f"measured_peak_centre="
        f"{v.get('measured_peak_centre_s')}",
        f"contains_measured_peak="
        f"{v.get('contains_measured_peak')}",
        f"top_peaks_at={v.get('top_peaks_at_s')}",
        f"top_peaks_in_segment="
        f"{v.get('top_peaks_in_segment_s')}",
        f"contains_top_peak={v.get('contains_top_peak')}",
        f"ai_climax={v.get('ai_climax_time_s')}",
        f"ai_climax_vs_measured_delta_s="
        f"{v.get('ai_climax_vs_measured_delta_s')}",
        f"climax_kill_pos={v.get('climax_kill_position')}",
        f"climax_kill_abs={v.get('climax_kill_abs_s')}",
        f"climax_kill_vs_ai_climax_delta_s="
        f"{v.get('climax_kill_vs_ai_climax_delta_s')}",
        f"climax_kill_vs_measured_delta_s="
        f"{v.get('climax_kill_vs_measured_delta_s')}",
        f"energy_flat={v.get('energy_flat')}",
        f"reliable={v.get('reliable')}",
    ]
    if isinstance(shifts, dict) and shifts:
        parts.append(f"shifts={shifts}")
    return " ".join(parts)



def summarize_music_analysis(analysis):
    """Measured music facts handed to the AI to interpret.

    The program only measures (BPM/beats/downbeats/energy peaks);
    what the structure means and where cuts/kills land is the
    AI's call (fix101)."""
    analysis = analysis if isinstance(analysis, dict) else {}
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    beats = [b for b in (analysis.get("beats") or [])
             if _is_number(b) and 0.0 <= b <= total]
    downbeats = [b for b in (analysis.get("downbeats") or [])
                 if _is_number(b) and 0.0 <= b <= total]
    curve = [_finite(v, 0.5)
             for v in (analysis.get("energy_curve") or [])]
    period = None
    if len(beats) >= 2:
        gaps = sorted(beats[i + 1] - beats[i]
                      for i in range(len(beats) - 1)
                      if 0.2 < beats[i + 1] - beats[i] < 1.5)
        if gaps:
            period = round(gaps[len(gaps) // 2], 3)
    peaks, quiet = [], []
    if curve and total > 0:
        # energy_curve is ~2 samples/sec; report 5s buckets
        per = max(1, int(round(5.0 / max(total / len(curve), 1e-6))))
        buckets = []
        for i in range(0, len(curve), per):
            seg = curve[i:i + per]
            buckets.append((round(i * total / len(curve), 1),
                            round(sum(seg) / len(seg), 2)))
        peaks = [t for t, v in sorted(
            buckets, key=lambda x: -x[1])[:5]]
        peaks.sort()
        quiet = [t for t, v in sorted(
            buckets, key=lambda x: x[1])[:3]]
        quiet.sort()
        climax_t = max(buckets, key=lambda x: x[1])[0] if buckets else None
    else:
        climax_t = None
    # fix217 finer material: bucket centres (start can be
    # up to 5s before the peak mass), sliding top windows,
    # and flat-curve flag so the AI knows when the energy
    # material cannot distinguish sections.
    _b5 = _energy_buckets(curve, total, 5.0)
    _top5 = _top_peak_buckets(_b5)
    if _top5:
        peaks = [round(b[0], 1) for b in _top5]
    _peak_centres = [round(min(total, b[0] + b[1] / 2.0), 2)
                     for b in _top5]
    _climax_centre = None
    if _b5:
        _pb = max(_b5, key=lambda b: b[2])
        _climax_centre = round(
            min(total, _pb[0] + _pb[1] / 2.0), 2)
    _means5 = [b[2] for b in _b5]
    _energy_flat = bool(_means5 and max(_means5)
                        - min(_means5)
                        < MUSIC_ENERGY_FLAT_RANGE)
    return {
        "duration": round(total, 1),
        "bpm": round(_finite(analysis.get("bpm"), 120.0), 1),
        "beat_period_s": period,
        "beats": len(beats),
        "downbeats_at": [round(float(d), 1)
                         for d in downbeats[:60]],
        # fix163: phrase boundaries (every 4 downbeats) as AI
        # material; music segment should start/end on a phrase
        # boundary, never cut mid-lyric/mid-phrase (Aimin).
        "phrase_boundaries_at": [round(float(d), 1) for d in
                                 downbeats[::4][:40]],
        "energy_peaks_at": peaks,
        "energy_peak_centres_at": _peak_centres,
        "energy_top_windows_5s": _top_energy_windows(
            curve, total),
        "energy_flat": _energy_flat,
        "quiet_at": quiet,
        "climax_candidate_at": climax_t,
        "climax_candidate_centre_at": _climax_centre,
        # fix130: onset-concentration (music mountain)
        # windows so push-in intervals can overlap them.
        "onset_dense_windows": onset_dense_windows(analysis),
        "engine": str(analysis.get("engine") or "?")[:32],
    }


def _clamp_num(value, lo, hi, default):
    return round(max(lo, min(hi, _finite(value, default))), 3)


def validate_edit_output_plan(result, n_shots, total):
    """Clamp the AI music interpretation / edit / output plan.

    Missing pieces stay None so execution falls back per-field
    to the previous rule values instead of discarding the whole
    AI direction."""
    result = result if isinstance(result, dict) else {}
    interp_raw = result.get("music_interpretation")
    interp = None
    if isinstance(interp_raw, dict) and interp_raw:
        interp = {
            "structure": str(interp_raw.get("structure") or "")[:200],
            "climax_time": (_clamp_num(
                interp_raw.get("climax_time"), 0.0,
                max(total, 0.0), 0.0)
                if _is_number(interp_raw.get("climax_time"))
                else None),
            "drop_time": (_clamp_num(
                interp_raw.get("drop_time"), 0.0,
                max(total, 0.0), 0.0)
                if _is_number(interp_raw.get("drop_time"))
                else None),
            "energy_arc": str(
                interp_raw.get("energy_arc") or "")[:200],
            "reason": str(interp_raw.get("reason") or "")[:300],
        }
    edit_raw = result.get("edit_plan")
    edit = []
    # fix130 composition allocation stamped per position so
    # plan_shots/render execute the AI grouping + colour plan
    # without re-reading the global plan.
    _groups, _gprob, _gderived = normalize_shot_groups(
        result.get("shot_groups"), n_shots,
        kill_order=result.get("kill_order"))
    _color_plan, _cprob, _cderived = \
        normalize_dominant_color_plan(
            result.get("dominant_color_plan"), n_shots)
    _finale_style, _fderived, _fprob = \
        normalize_finale_style(result.get("finale_style"))
    _group_of = {}
    for _gi, _g in enumerate(_groups):
        for _pos in _g["kill_positions"]:
            _group_of[_pos] = (_gi, _g)
    if isinstance(edit_raw, list):
        for i in range(n_shots):
            row = edit_raw[i] if i < len(edit_raw) else None
            if not isinstance(row, dict):
                row = {}
            e = {}
            _gi, _g = _group_of.get(i, (i, {
                "kill_positions": [i],
                "emphasis_positions": [i]}))
            e["shot_group_id"] = _gi
            e["group_kill_positions"] = list(
                _g["kill_positions"])
            e["group_emphasis_positions"] = list(
                _g["emphasis_positions"])
            e["group_derived"] = _gderived
            if _color_plan:
                e["dominant_color"] = _color_plan[i]
            if i == n_shots - 1:
                e["finale_style"] = _finale_style
            if _is_number(row.get("shot_duration_seconds")):
                # fix139: 15s cap only for grouped members;
                # singletons stay <=7.5s (probe: AI maxed
                # every shot to 15s, segment_fill=7.6).
                _cap = (15.0 if len(
                    _g.get("kill_positions") or []) > 1
                    else 7.5)
                e["shot_duration_seconds"] = _clamp_num(
                    row["shot_duration_seconds"],
                    SHOT_DURATION_MIN_S, _cap, 5.2)
            if _is_number(row.get("pre_kill_seconds")):
                e["pre_kill_seconds"] = _clamp_num(
                    row["pre_kill_seconds"], 2.0, 5.5, 4.0)
            if row.get("cut_on") in VALID_CUT_ON:
                e["cut_on"] = row["cut_on"]
            if row.get("kill_on") in VALID_KILL_ON:
                e["kill_on"] = row["kill_on"]
            if row.get("transition_in") in VALID_TRANSITIONS:
                e["transition_in"] = row["transition_in"]
            if _is_number(row.get("transition_seconds")):
                # Aimin rule: crossfade never exceeds 0.15s
                e["transition_seconds"] = _clamp_num(
                    row["transition_seconds"], 0.0,
                    XFADE_DURATION, XFADE_DURATION)
            _profile = normalize_neg_list(
                result.get("neg_profile"), NEG_PROFILE_MAX,
                "neg_profile")[0]
            if "neg_no_xfade" in _profile:
                # fix134: execute the AI's declared restraint
                # (see neg_global_problems).
                e["transition_in"] = "cut"
                e["transition_seconds"] = 0.0
            if row.get("source") in VALID_SOURCES:
                e["source"] = row["source"]
            if row.get("reason"):
                e["reason"] = str(row["reason"])[:200]
            edit.append(e)
    out_raw = result.get("output_plan")
    output = None
    if isinstance(out_raw, dict) and out_raw:
        output = {}
        # fix210: fades/ducking prohibited -- forced off even if
        # an old plan specifies them; game volume capped at
        # unity (attenuation only, never amplified).
        output["fade_in_seconds"] = 0.0
        output["fade_out_seconds"] = 0.0
        output["sfx_ducking"] = "none"
        if _is_number(out_raw.get("bgm_volume")):
            output["bgm_volume"] = _clamp_num(
                out_raw["bgm_volume"], BGM_VOLUME_RANGE[0],
                BGM_VOLUME_RANGE[1], 0.55)
        if _is_number(out_raw.get("game_volume")):
            output["game_volume"] = _clamp_num(
                out_raw["game_volume"], GAME_VOLUME_RANGE[0],
                GAME_VOLUME_RANGE[1], 0.90)
        if _is_number(out_raw.get("beat_pulse")):
            output["beat_pulse"] = _clamp_num(
                out_raw["beat_pulse"], 0.0, 1.0, 0.5)
        if out_raw.get("reason"):
            output["reason"] = str(out_raw["reason"])[:200]
        if not output:
            output = None
    return interp, edit, output


def build_master_prompt(analysis, kills, cfg):
    """Prompt where the AI is the director of everything."""
    analysis = analysis if isinstance(analysis, dict) else {}
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    lo, hi = _master_target_range(cfg, total, len(kills))
    shot_s = _master_shot_seconds(cfg)
    curve = analysis.get("energy_curve") or []
    # fix217: energy in 2-second buckets (was 5s; a short
    # drop/chorus hit was diluted) with timestamps, so the
    # AI can actually choose where the segment starts.
    buckets = [f"{b[0]:.0f}s:{b[2]:.2f}"
               for b in _energy_buckets(curve, total, 2.0)]
    try:
        from .camera_presets import (
            preset_menu_text, get_preset_names)
        preset_options = preset_menu_text()
        preset_names = "|".join(get_preset_names())
    except ImportError as _exc:
        _except_log("build_master_preset_import", _exc,
                    once=True)
        preset_options = "  - orbit_right"
        preset_names = "orbit_right"
    lines = [
        technique_usage_table([]), "",
        JANETTO_STYLE_DOC, "",
        "あなたはLeague of Legendsモンタージュの演出家です。",
        "音楽解析の解釈・音楽区間・使うキルと順番・音ハメ編集"
        "（各ショットの長さ、カット位置、キルを置くビート、"
        "遷移）・出力構成（フェード、BGM/ゲーム音量、"
        "multiangleの素材選択）・カメラ・エフェクト・色味・"
        "スロー/加速・スキルショット強調まで、全ての演出を"
        "あなたが決めてください。プログラムは撮影・HUD消し・"
        "追従と音楽の測定（BPM/ビート/エネルギー計算）、"
        "あなたの編集/出力計画の実行・安全範囲へのクランプ"
        "だけを行います。",
        "",
        "# 音楽",
        f"- 全長: {total:.1f}秒, BPM: "
        f"{_finite(analysis.get('bpm'), 120.0):.0f}",
        f"- 使う区間の長さ: {lo:.0f}〜{hi:.0f}秒の範囲で決める",
        f"- kill_orderには全{len(kills)}件を重複なく並べること"
        "（最後がフィナーレ）。1件でも落とすと不可。"
        "音楽区間はショット合計と一致させること（fill 90〜102%）",
        f"- エネルギー(2秒ごと): {' '.join(buckets[:180])}",
        "- ダウンビート時刻(秒): " + " ".join(
            f"{_finite(b, 0.0):.1f}" for b in
            (analysis.get("downbeats") or [])[:80])
        + "（キルはダウンビート、 カットはビートに置く。 "
        "BPM200級は倍テンポの可能性、ダウンビート間隔を正とする）",
        f"- 解析要約: {summarize_music_analysis(analysis)}",
        "- まず音楽を解釈すること（構成、クライマックス/ドロップ"
        "の位置、エネルギーの弧）。盛り上がりに一番強いキルが"
        "来るよう、区間の開始位置とキル順を組むこと",
        "- 解析要約のenergy_peaks_at/climax_candidate_atが実測の"
        "盛り上がり。解釈はそれに合わせ、区間はピークを含むよう"
        "選ぶこと。出力形式の数値はプレースホルダでコピー禁止。"
        "ショットごとに長さ・遷移・素材・カメラを変えること",
        "- music_interpretationのclimax_time/drop_timeとreasonに"
        "書く時刻は、選んだ区間（music_start〜music_start+"
        "music_duration）の中に収めること。区間外の盛り上がりを"
        "理由に書かない（区間と理由のずれ禁止）。"
        "climax_timeは曲全体の山ではなく区間の中の山で、"
        "music_start <= climax_time <= music_start+music_duration"
        "を必ず満たすこと",
        "- 音ハメ: カットとキル瞬間をダウンビート/ビートに置く"
        "かショットごとに決める。ただし1戦闘ワンカットが核で、"
        "戦闘をビートごとに細切れにしないこと",
        "",
        "# キル候補（番号で選ぶ）",
    ]
    for i, k in enumerate(kills[:80]):
        lines.append(
            f"- {i}: kill@{_finite(k.get('time'), 0.0):.1f}s, "
            f"skillshot={bool(k.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(k.get('multi_kill_count'), 1))))}, "
            f"killer={str(k.get('killer') or '?')[:48]}, "
            f"victim={str(k.get('victim') or '?')[:48]}")
    lines += [
        "",
        "# カメラプリセット",
        preset_options,
        TECHNIQUE_CATALOG_COMPACT,
        "",
        "# 出力形式（JSONのみ、説明文不要）",
        "{",
        '  "mood": "energetic|cinematic|dramatic",',
        '  "music_start": <開始秒>,',
        '  "music_duration": <区間秒>,',
        '  "kill_order": [<キル候補の番号>, ...],',
        '  "kill_order_reasons": [{"kill_index": <kill_orderと'
        '同じ順の番号>, "role": "intro|build|drop|climax|outro",'
        ' "reason": "その位置に置く理由"}],',
        '  "music_interpretation": {"structure": "構成の解釈",'
        ' "climax_time": <秒>, "drop_time": <秒>,'
        ' "energy_arc": "エネルギーの弧", "reason": "理由"},',
        '  "edit_plan": [{"shot_duration_seconds": 5.2,'
        ' "pre_kill_seconds": 4.0,'
        ' "cut_on": "downbeat|beat|energy_peak|free",'
        ' "kill_on": "downbeat|beat|free",'
        ' "transition_in": "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|dissolve|zoomin|pixelize|circleopen",'
        ' "transition_seconds": 0.15,'
        ' "source": "recording|replay|auto"}],',
        '  "output_plan": {"bgm_volume": 0.55,'
        ' "game_volume": 0.90, "beat_pulse": 0.5,'
        ' "reason": "理由"},',
        '  "shots": [',
        '    {',
        '      "tier": "quiet|medium|hot",',
        '      "lut": "warm|greencut|sun|haze",',
        f'      "camera_preset": "{preset_names}",',
        '      "camera_distance_mult": 1.25,',
        '      "camera_yaw_offset_deg": 0,',
        '      "camera_base_yaw_deg": 0,',
        '      "camera_pitch_deg": 42,',
        '      "camera_track_target": "protagonist|victim|midpoint",',
        '      "target_focus": {"killer": 0.7, "victim": 0.3},',
        '      "target_focus_fallback": "killer_only|victim_only|raise",',
        '      "punch_strength": 0.10,',
        '      "transition_in": "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|dissolve|zoomin|pixelize|circleopen",',
        '      "speed_ramp_fast": 1.08,',
        '      "speed_ramp_slow": 0.60,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "skillshot_emphasis": 0.7,',
        '      "effect_enhance_strength": 0.7,',
        '      "effect_enhance_window_before": 0.15,',
        '      "effect_enhance_window_after": 0.35,',
        '      "skillshot_timing": "pre_kill|kill|post_kill",',
        '      "saturation": 1.08,',
        '      "contrast": 1.08,',
        '      "bloom_opacity": 0.16,',
        '      "shake": 0.8,',
        '      "shake_intensity": "weak|medium|strong",',
        '      "flash_brightness": 0.15,',
        '      "cinema_bar_fraction": 0.06,',
        '      "viewpoint_sequence": ["wide_establish", "push_in"],',
        '      "kill_effect": "flash|ca_pulse|bloom_burst|zoom_punch|lens_barrel|lens_pincushion|edge_pop|monochrome_flash|color_invert|light_streak|afterimage|radial_blur|perspective_tilt|rotate_tilt|none",',
        '      "techniques": ["<camera系id>", "<appearance系id>", "<color/audio系id>"],',
        '      "camera_kill_moment": {"primary_technique": "<キル時カメラ18種かシェイク5種>", "secondary_technique": null, "intensity": "weak|medium|strong", "timing": "before|at|after"},',
        '      "beat_effect": "none|camera_pulse|effect_pulse|both",',
        '      "camera_mode": "preset|free",',
        '      "camera_keyframes": [{"beat_offset": 0, "yaw": 0, "pitch": 48, "dist": 2100, "easing": "smoothstep"}],',
        '      "motion_blur": "none|low|medium|strong",',
        '      "subject_occupancy_target_pct": 10,',
        '      "emphasis_primary": "push_in|color|shake|blur|glow|none",',
        '      "dominant_color": "gold|violet|cyan|orange|red|teal|white|mono",',
        _fix218_schema('      '),
        '      "push_in_rate_pct_per_s": 25, "push_in_duration_s": 1.8,',
        '      "push_in_curve": "accelerate|ease_in|ease_out|ease_in_out|smoothstep|linear",',
        '      "pull_back_after_push": true',
        '    }',
        '  ],',
        '  "shot_groups": [{"kill_positions": [<連続位置>],'
        ' "emphasis_positions": [<強調位置>], "reason": "理由"}],',
        '  "dominant_color_plan": [<支配色>],',
        '  "finale_style": '
        '"climax|lingering|hero_hold|pull_back_fade",',
        '  "neg_profile": ["<neg_* id、最大4個。空リスト可>"],',
        f'  "total_pass_budget": {len(kills) + 4},',
        '  "reason": "全体の構成理由を日本語で"',
        "}",
        "",
        "# 判断基準",
        "- beat_effectは音ハメ演出（camera_pulse/effect_pulse/"
        "both/none）。クライマックスはbothで派手に",
        "- viewpoint_sequenceは1ショット内の視点順序（1〜3個）、"
        "kill_effectはキル瞬間の強調。どちらもショットごとに"
        "変え、skillshot_colorを全ショット同じ色にしない",
        f"- kill_orderの番号は0〜{max(0, len(kills) - 1)}の範囲内のみ。"
        "出力形式の<...>はプレースホルダで、数値をコピーしないこと",
        "- shotsとedit_planはkill_orderと同じ個数・同じ順番で返す",
        "- shot_duration_seconds 単独3.2〜7.5、グループ各件のみ最大15で合計がキル間隔+2.8秒以上、pre_kill_seconds "
        "2.0〜5.5（キル前を十分見せる）。合計が音楽区間に"
        "収まるよう配分する。finaleは余韻長め",
        "- キル後の尻尾（shot_duration-pre_kill）が長いと画面外の戦闘音や"
        "アナウンスが流れる。尻尾は原則2秒前後まで、長くするなら"
        "finaleの余韻として意図がある時だけ（fix205材料）",
        "- transition_seconds 0〜0.15。sourceはmultiangle版の"
        "素材選択（録画=実プレイ原寸、replay=3D撮影）。"
        "replayonly版は常に3D",
        "- output_plan: bgm_volume 0.25〜0.90、"
        "game_volume 0.20〜1.00、beat_pulse 0〜1。"
        "ダッキングと音フェードは禁止（指定しない）。BGMは"
        "ゲーム音より少し大きい程度にプログラムがBGMを下げて"
        "合わせる。ゲーム音は増幅しない",
        "- openingはmedium基本、finale（最後）はhot必須で"
        "一番強いキル（マルチ/スキルショット）を置く",
        "- 全ショットをquietにしない。音楽エネルギーが高い"
        "位置のショットはhot/medium",
        "- スキルショットはskillshot_emphasis高め、lut=sun、"
        "camera_preset=close_quarterまたはpush_in、"
        "saturation/bloomでスキル・スキンVFXを強調",
        "- camera_base_yaw_deg -180〜180が撮影方向そのもの（0=青側デフォルト、±45=斜め、±90=真横、±135=赤側斜め、180=赤側/背面。全方向から撮れる。同じ方向ばかりにせず、場面と履歴であなたが選ぶ）、camera_yaw_offset_deg -30〜30はその方向まわりの微調整、camera_pitch_deg "
        "25〜65（25-35=ローアングル山場、40-48=通常、55-65=俯瞰。"
        "全ショット同じ高さにしない）、camera_distance_mult "
        "0.75〜1.35（基本は広く1.15-1.35、決めどころだけ寄る。"
        "ずっと近い画禁止）。カメラ速度2.5度/秒以下・HUD非表示は"
        "プログラム側で必ず守る。主人公と被害者の2人が画に入る"
        "よう焦点と距離もプログラムが保証する（主人公だけの"
        "アップ禁止）",
        "- 色味はあなたが決める: saturation 0.95-1.15、"
        "contrast 0.98-1.12、bloom_opacity 0.05-0.22、"
        "flash_brightness 0.05-0.20。紫一色・白飛び禁止",
        "- speed_ramp_fast 1.00〜1.12（キル前加速、早送りにしない）、"
        "speed_ramp_slow 0.50〜0.85（キル瞬間スロー）",
        "- 文字・フィルムグレイン・色収差・ビネットは禁止",
        "- shots/edit_plan/output_plan/music_interpretationの"
        "全フィールド必須。欠けると訂正再質問の後、作成停止になる",
        "- camera_presetを3ショット連続で同じにしない",
        FIX218_GUIDANCE,
        "- cinema_bar_fraction: 上下黒帯 0〜0.15（通常は小さく、"
        "フィナーレだけ大きく）",
    ]
    return "\n".join(l for l in lines if l)


def validate_master_plan(result, analysis, kills, cfg):
    """Clamp the AI master plan to executable bounds.

    Returns None when unusable (caller falls back to rules and
    says so).  Music start/duration and kill order are the AI's;
    only range/beat safety is enforced here.
    """
    if not isinstance(result, dict):
        return None
    analysis = analysis if isinstance(analysis, dict) else {}
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    if not kills:
        return None
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    if total <= 0:
        return None
    lo, hi = _master_target_range(cfg, total, len(kills))
    shot_s = _master_shot_seconds(cfg)
    duration = _finite(result.get("music_duration"), 0.0)
    if duration <= 0:
        return None
    duration = max(lo, min(hi, duration))
    start = _finite(result.get("music_start"), -1.0)
    if start < 0:
        return None
    # fix217: record every program shift of the AI segment
    # (clamp/snap/phrase/fill) so the post-shift peak
    # re-check below is auditable in the log/direction.
    _shifts217 = {
        "ai_start_s": round(start, 3),
        "ai_duration_s": round(
            _finite(result.get("music_duration"), 0.0), 3),
        "clamped_duration_s": round(duration, 3),
        "snap_shift_s": 0.0,
        "phrase_shift_s": 0.0,
        "fill_duration_delta_s": 0.0,
        "fill_start_shift_s": 0.0,
    }
    start = max(0.0, min(start, max(0.0, total - duration)))
    _shifts217["clamp_start_shift_s"] = round(
        start - _shifts217["ai_start_s"], 3)
    # Snap the AI-chosen start to the nearest downbeat/beat the
    # program measured (execution detail, +-0.6s only).
    grid = [b for b in (analysis.get("downbeats")
                        or analysis.get("beats") or [])
            if _is_number(b) and 0.0 <= b <= total - duration]
    if grid:
        near = min(grid, key=lambda b: abs(b - start))
        if abs(near - start) <= 0.6:
            _shifts217["snap_shift_s"] = round(
                float(near) - start, 3)
            start = float(near)
    # fix163: end on a phrase boundary (every 4 downbeats).
    # Shift start (duration/edit sum preserved) by <=4s so
    # start+duration lands on a phrase boundary instead of
    # cutting mid-lyric (montage_40 ended mid-phrase).
    _phrases = [float(b) for b in
                (analysis.get("downbeats") or [])[::4]
                if _is_number(b)]
    if _phrases:
        _end = start + duration
        _near_end = min(_phrases, key=lambda b: abs(b - _end))
        _shift = _near_end - _end
        if 0.05 < abs(_shift) <= 4.0 and \
                0.0 <= start + _shift <= total - duration:
            _shifts217["phrase_shift_s"] = round(_shift, 3)
            start = start + _shift
    order_raw = result.get("kill_order")
    if not isinstance(order_raw, list) or not order_raw:
        return None
    order, seen = [], set()
    for idx in order_raw:
        if isinstance(idx, bool) or not isinstance(idx, (int, float)):
            continue
        idx = int(idx)
        if 0 <= idx < len(kills) and idx not in seen:
            seen.add(idx)
            order.append(idx)
    if not order:
        return None
    # fix112: never drop AI-chosen kills to fit the segment
    # (montage_10 lost 8/13).  If the AI edit_plan total exceeds
    # its segment, extend the segment inside the music instead;
    # the fill gate in ask_ai_master_plan re-asks the AI when
    # segment and shots disagree, so this is execution only.
    _fill = segment_fill(result)
    if _fill is not None and _fill > 1.02:
        _pre_fill_start, _pre_fill_dur = start, duration
        duration = min(total, duration * _fill)
        start = max(0.0, min(start, max(0.0, total - duration)))
        _shifts217["fill_duration_delta_s"] = round(
            duration - _pre_fill_dur, 3)
        _shifts217["fill_start_shift_s"] = round(
            start - _pre_fill_start, 3)
    shots_raw = result.get("shots")
    shots = []
    for i in range(len(order)):
        row = {}
        if isinstance(shots_raw, list) and i < len(shots_raw) \
                and isinstance(shots_raw[i], dict):
            row = dict(shots_raw[i])
        row["shot_id"] = f"shot-{i + 1:03d}"
        # fix130 direction: declared vs effective side by side
        row["declared_kill_effect"] = row.get("kill_effect")
        row["effective_kill_effects"] = effective_kill_effects(
            _row_techniques(row), row.get("kill_effect"))
        row.setdefault("shake_intensity", "medium")
        shots.append(row)
    mood = result.get("mood")
    interp, edit, output = validate_edit_output_plan(
        result, len(order), total)
    _shifts217["final_start_s"] = round(start, 3)
    _shifts217["final_duration_s"] = round(duration, 3)
    _shifts217["total_start_shift_s"] = round(
        start - _shifts217["ai_start_s"], 3)
    # fix217: re-check AFTER snap/phrase/fill shifts; the
    # verified segment is the executed one, not the raw ask.
    _peak_verification217 = music_peak_verification(
        analysis, start, duration, interp=interp,
        edit_plan=edit,
        kill_order_reasons=_normalized_kill_order_reasons(
            result, order))
    _groups, _gprob, _gderived = normalize_shot_groups(
        result.get("shot_groups"), len(order),
        kill_order=order)
    _color_plan, _cprob, _cderived = \
        normalize_dominant_color_plan(
            result.get("dominant_color_plan"), len(order))
    _finale_style, _fderived, _fprob = \
        normalize_finale_style(result.get("finale_style"))
    return {
        "music_start": round(start, 3),
        "music_duration": round(duration, 3),
        "kill_order": order,
        "kill_order_reasons": _normalized_kill_order_reasons(
            result, order),
        # fix128 additive: which AI candidate was kept per shot
        # (absent on pre-fix128 cached plans -> None).
        "diversity_selection": _sanitized_diversity_selection(
            result.get("diversity_selection")),
        "shots": shots,
        "mood": mood[:64] if isinstance(mood, str) else None,
        "reason": str(result.get("reason") or "")[:300],
        # fix101: AI music interpretation / edit / output plan
        "music_interpretation": interp,
        "music_peak_verification": _peak_verification217,
        "music_segment_shifts": _shifts217,
        "music_analysis_summary": summarize_music_analysis(analysis),
        "edit_plan": edit,
        "output_plan": output,
        # fix130 composition layer (derived flags show when
        # an old plan carried no AI composition choice).
        "shot_groups": _groups,
        "shot_groups_derived": _gderived,
        "dominant_color_plan": _color_plan,
        "dominant_color_plan_derived": _cderived,
        # fix153: AI-chosen base grade (soft, may be None).
        "base_grade": normalize_base_grade(
            result.get("base_grade")),
        "color_base": color_base_metrics(
            shots, result.get("base_grade"), _color_plan),
        "finale_style": _finale_style,
        "finale_style_derived": _fderived,
        # fix131 negative-technique declaration + metrics
        "neg_profile": normalize_neg_list(
            result.get("neg_profile"), NEG_PROFILE_MAX,
            "neg_profile")[0],
        "neg_metrics": neg_metrics({
            "neg_profile": result.get("neg_profile"),
            "shots": shots, "edit_plan": edit,
            "kill_order": order,
            "shot_groups": result.get("shot_groups")}),
        "neg_gate_retry_count": result.get(
            "neg_gate_retry_count"),
        "neg_gate_raise_count": result.get(
            "neg_gate_raise_count"),
        "composition_metrics": composition_metrics({
            "kill_order": order, "edit_plan": edit,
            "shot_groups": result.get("shot_groups"),
            "dominant_color_plan":
                result.get("dominant_color_plan"),
            "finale_style": result.get("finale_style")}),
        "composition_problems": composition_problems({
            "kill_order": order, "edit_plan": edit,
            "shot_groups": result.get("shot_groups"),
            "dominant_color_plan":
                result.get("dominant_color_plan"),
            "finale_style": result.get("finale_style")}),
        "unit_shot_soft": unit_shot_soft_score({
            "kill_order": order,
            "kill_order_reasons":
                result.get("kill_order_reasons"),
            "edit_plan": edit,
            "shot_groups": result.get("shot_groups"),
            "dominant_color_plan":
                result.get("dominant_color_plan")}),
        "model": AI_MODEL,
    }


def _music_mismatch(plan):
    """AI segment vs its own interpretation mismatch (montage_5:
    chose 0-23.4s while reason cited the 20-35s peak)."""
    if not isinstance(plan, dict):
        return None
    interp = plan.get("music_interpretation") or {}
    start = _finite(plan.get("music_start"), 0.0)
    end = start + _finite(plan.get("music_duration"), 0.0)
    for key in ("climax_time", "drop_time"):
        t = interp.get(key)
        if _is_number(t) and not (start - 0.5 <= t <= end + 0.5):
            return (f"{key}={t:.1f}s が選んだ区間 "
                    f"{start:.1f}-{end:.1f}s の外")
    return None



def _shot_groups_example(n):
    """fix132: concrete consecutive-partition skeleton.

    montage_27 (2026-12-21) failed all 5 global attempts:
    the model wrote kill candidate numbers into
    kill_positions (partition came back as a shuffled
    permutation like [3,0,4,5,7,8,2,1,6]) instead of
    kill_order positions 0..n-1 in ascending consecutive
    groups.  A copyable example for the actual n fixes the
    shape; which kills group together stays the AI's call.
    """
    n = max(0, int(n or 0))
    groups, pos, sizes = [], 0, (2, 3, 2, 2, 3)
    i = 0
    while pos < n:
        size = min(sizes[i % len(sizes)], n - pos)
        if n - pos - size == 1 and size > 1:
            size -= 1
        groups.append(list(range(pos, pos + size)))
        pos += size
        i += 1
    return groups


def build_global_prompt(analysis, kills, cfg):
    """fix112 Phase 1: global direction only (no per-shot detail).

    One 13-shot JSON overflowed the output budget and the AI
    truncated kill_order to 5 (montage_10).  Phase 1 decides
    music segment + ALL kills order + edit/output plan; Phase 2
    asks per-shot detail one shot at a time."""
    analysis = analysis if isinstance(analysis, dict) else {}
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    lo, hi = _master_target_range(cfg, total, len(kills))
    n = len(kills)
    curve = analysis.get("energy_curve") or []
    # fix217: 2s buckets (was 5s) as AI material.
    buckets = [f"{b[0]:.0f}s:{b[2]:.2f}"
               for b in _energy_buckets(curve, total, 2.0)]
    lines = [
        JANETTO_TIER1, "",
        # fix136 budget: Tier1 only in global (style
        # doc compact dropped; principles carry it).
        "あなたはLeague of Legendsモンタージュの演出家です。"
        "全ての演出をあなたが決めます。プログラムは撮影・HUD消し・"
        "追従・音楽測定・安全クランプだけを行います。",
        "",
        "# 今回の仕事（全体構成のみ。ショット詳細は後で1件ずつ聞く）",
        f"- キル候補は全部で{n}件。kill_orderには{n}件全てを"
        f"0〜{max(0, n - 1)}の番号で重複なく並べること。"
        "1件でも落とすと訂正再質問の後、作成停止になる。"
        "順番はあなたの演出判断（最後がフィナーレ、一番強いキル）",
        "- kill_order_reasons: kill_orderと同じ個数・同じ順で、"
        "各キルのrole（intro/build/drop/climax/outro）とreasonを"
        "必ず書くこと。最初はintro、最後はoutro、4件以上なら"
        "climaxを1件以上置くこと。理由なし・roleなしは訂正再質問"
        "の後、作成停止になる",
        f"- kill_order_reasonsの形（{n}件の例）: "
        '[{"kill_index": kill_order[0]と同じ番号, "role": "intro",'
        ' "reason": "理由"}, {"kill_index": kill_order[1]と同じ番号,'
        ' "role": "build", "reason": "理由"}, ... '
        '{"kill_index": kill_orderの最後と同じ番号,'
        ' "role": "outro", "reason": "理由"}]。'
        "途中の1件以上をclimaxにすること（4件なら"
        "intro/build/climax/outro等）。kill_indexは"
        "kill_orderの同じ位置の番号をそのまま写すこと"
        "（0,1,2...と振り直さない）",
        f"- 音楽全長{total:.1f}秒、BPM"
        f"{_finite(analysis.get('bpm'), 120.0):.0f}。"
        f"使う区間は{lo:.0f}〜{hi:.0f}秒で決めること",
        "- 区間長とショット合計を一致させること: edit_planの"
        "shot_duration_seconds合計（遷移の重なりを引く）が"
        "music_durationの90〜102%に収まること。"
        "音楽が余る区間・ショットが溢れる区間は不可。"
        f"目安は1ショット{lo / max(1, n):.1f}〜{hi / max(1, n):.1f}秒",
        "- shot_duration_seconds 単独3.2〜7.5、グループ各件のみ最大15で合計がキル間隔+2.8秒以上、pre_kill_seconds "
        "2.0〜5.5（キル前を十分見せる）。finaleは余韻長め",
        "- 音ハメ: kill_onは原則downbeat、cut_onはbeatかdownbeat。"
        "BPM200級は倍テンポの可能性、ダウンビート間隔を正とする",
        f"- エネルギー(2秒ごと): {' '.join(buckets[:180])}",
        "- ダウンビート時刻(秒): " + " ".join(
            f"{_finite(b, 0.0):.1f}" for b in
            (analysis.get("downbeats") or [])[:80]),
        f"- 解析要約: {summarize_music_analysis(analysis)}",
        f"- total_pass_budget: 全ショットの撮影パターン総数"
        f"（{n}〜{n + 7}）をあなたが最初に配分する。山場/フィナーレは"
        "複数パターン別撮り、静かなショットは1パターンが目安。"
        "各ショットのパターン詳細は後で聞く",
        "- music_interpretationのclimax_time/drop_timeは選んだ"
        "区間の中に収めること。盛り上がりに一番強いキルが来るよう"
        "区間開始とキル順を組むこと。数値プレースホルダのコピー禁止",
        "- climax_timeは曲全体の山ではなく、選んだ区間の中の山。"
        "必ず music_start <= climax_time <= "
        "music_start+music_duration を満たすこと（drop_timeも同じ）。"
        "曲全体の山（energy_peaks_at/climax_candidate_at）を"
        "使うなら、その時刻を含むようmusic_start/music_durationを"
        "選ぶこと。区間外のclimax_timeは訂正再質問になる",
        "- fix217検証: 選んだ区間は実測エネルギーで検証される"
        "（同尺全窓のパーセンタイル、上位ピーク包含、climax"
        "キルとの差）。上位ピークを1つも含まない/下位10%未満"
        "の区間は名前付きで再質問する。静かな区間が意図なら"
        "reasonに明記して再提示すればその判断を採用する。"
        "プログラムが区間を選ぶことはない。解析要約の"
        "energy_peak_centres_at/energy_top_windows_5sが"
        "ピーク中心の実測位置",
        # fix130 composition layer: battle-unit grouping,
        # dominant colour allocation, finale style, onset
        # mountain synchronisation (all AI choices).
        "- グループ化はgroup_pairsで答えること: 下の候補ペア"
        "（同じ戦闘の連続キル、間隔25秒以内）から束ねたい"
        "ペアだけを [[番号,番号],...] で選び、束ねないなら"
        "空リスト[]。候補に無い組み合わせは書かない。"
        f"候補ペア: {group_candidate_material(kills)}。"
        f"場面繰り返し注意: {scene_repeat_material(kills)}。"
        "kill_orderで隣り合うペアだけが1shotに束ねられる"
        "ので、束ねたいキルはkill_orderでも隣に置くこと。"
        "shot_groups欄は書かなくてよい（group_pairsから"
        "プログラムが変換する）",
        "- shot_groups必須: kill_positionsはキル候補の番号"
        "ではなく、kill_orderの中の位置（0から順に"
        f"0〜{max(0, n - 1)}）を書くこと。位置を昇順に"
        "連続グループへ分け、全位置をちょうど1回ずつ使う"
        "（例: kill_positionsの並びは "
        f"{_shot_groups_example(n)} のような形。数字の"
        "並び自体はコピーせず、同じ戦闘の連続キルを"
        "1グループ=1shotに束ねる判断はあなたがする。"
        "1グループ1〜4キル、emphasis_positionsも同じ"
        "位置の数字で指定。kill_orderの並び通りにキル候補"
        "番号で書いても同じ意味として受理する）。"
        "束ねるのは同じ戦闘の連続キルだけ: kill_order順でソース時刻が増え、最初と最後のキル間隔25秒以内のものだけ1グループにできる。数分離れた別戦闘のキルを束ねると連続撮影できず訂正再質問になる。離れたキルは単独shotにすること。グループ各件のshot_duration_seconds合計はキル間隔+2.8秒以上にすること。"
        "1キル1shotも選べるが、"
        "ショット尺は実行範囲（単独3.2-7.5秒、グループ"
        "各件最大15秒）であなたが決める。"
        "kill_order/edit_planは従来通り全キル分"
        "返し、groupingはその上の構成判断",
        # fix153/154 colour (Aimin): janetto method -- one
        # consistent base grade, climax accent only.  Soft
        # guidance; mostly-one-colour plans are legitimate
        # base consistency and never hard-stop.
        "- 色ベース必須判断（構造だけジャネット方式）: "
        "動画全体のベースグレードを1つ決めること。"
        "土台の色味自体はAI自由で好きな色味でよい"
        "（土色系に寄せる必要なし）。base_gradeに"
        "lut（warm|greencut|sun|haze）とdominant_family"
        "（ベース色系統1〜2色）を宣言し、通常ショットは"
        "その色味を維持する。色味をショットごとに"
        "バラバラにしない。差し色はclimax/hot/finaleだけ",
        "- 色の前提（fix215）: 土台グレードは全体で固定し"
        "ショットごとに動かさない。強化するのはスキル/"
        "スキンのエフェクトだけ（画面全体ではない）。"
        "各shotでeffect_enhance_strength/window_before/"
        "window_afterをあなたが決める（0=強調なしも正当）",
        "- fix218全体配分: 遷移マスク・ズーム種・到達"
        "タイミング・メリハリは各shotでAIが決める。全体で"
        "同じ種類ばかりにせず、接近の速い場面はapproach_end"
        "到達、静かな場面はslow_push/static_hold、転換は"
        "pull_back_reveal等、場面の緩急で配分すること",
        "- dominant_color_plan必須: kill_orderと同じ個数で"
        "各位置の支配色（gold|violet|cyan|orange|red|teal|"
        "white|mono）を先に配分。意味は各位置の支配色で、"
        "通常位置はベース系統、climax/hot/finaleだけ差し色。"
        "大半が同色でも土台一貫として正当で、色数や比率で"
        "止めない。判断はAIに任せる。"
        "配分例(形だけの例。色自体は写さず自由に選ぶ): "
        "ベースA,ベースB,ベースA,ベースB,"
        "差し色(climax),ベースA,ベースB,差し色(finale),"
        "ベースA,ベースB のようにベース系統+山場アクセント構成",
        UNIT_SHOT_GUIDANCE,
        BASE_GRADE_CANDIDATES_TEXT,
        MOTION_TARGET_TEXT,
        CAMERA_ALLOCATION_TEXT,
        JANETTO_SPEC_V31_TEXT,
        _champion_material_from_cfg(cfg),
        "- finale_style必須: climax（最後最大）|lingering"
        "（余韻で静かに閉じる）|hero_hold（決め画保持）|"
        "pull_back_fade（引き+フェード）からあなたが選ぶ。"
        "kill_order_rolesのoutroとは独立の判断",
        "- neg_profile必須宣言: 全体の姿勢として使わない"
        "技法neg_*を最大4個（空リスト=インパクト型で正当、"
        "techniques上限6とは別枠）。neg_no_xfadeを選ぶなら"
        "edit_plan全件 transition_in=\"cut\" かつ "
        "transition_seconds=0 にすること（0.06でも矛盾で"
        "訂正再質問になる）。" + NEG_CATALOG_TEXT,
        f"- onset集中区間（音の山、実測）: "
        f"{onset_dense_windows(analysis)}。寄り区間は拍の"
        "一点でなくこの山区間に重ねるよう、区間開始と"
        "shot_duration/pre_killを組むこと",
        "",
        "# キル候補（番号で全件並べる）",
    ]
    for i, k in enumerate(kills[:80]):
        lines.append(
            f"- {i}: kill@{_finite(k.get('time'), 0.0):.1f}s, "
            f"skillshot={bool(k.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(k.get('multi_kill_count'), 1))))}, "
            f"killer={str(k.get('killer') or '?')[:48]}, "
            f"victim={str(k.get('victim') or '?')[:48]}")
    lines += [
        "",
        "# 出力形式（JSONのみ、説明文不要）",
        "{",
        '  "mood": "energetic|cinematic|dramatic",',
        '  "music_start": <開始秒>,',
        '  "music_duration": <区間秒>,',
        f'  "kill_order": [<0〜{max(0, n - 1)}の全番号を演出順に>],',
        f'  "kill_order_reasons": [{{"kill_index": <kill_orderと'
        f'同じ順の番号>, "role": "intro|build|drop|climax|outro",'
        f' "reason": "その位置に置く理由"}} x{n}件],',
        '  "music_interpretation": {"structure": "構成の解釈",'
        ' "climax_time": <秒>, "drop_time": <秒>,'
        ' "energy_arc": "エネルギーの弧", "reason": "理由"},',
        f'  "edit_plan": [<{n}件。各件 {{"shot_duration_seconds": 4.5,'
        ' "pre_kill_seconds": 3.4,'
        ' "cut_on": "downbeat|beat|energy_peak|free",'
        ' "kill_on": "downbeat|beat|free",'
        ' "transition_in": "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|dissolve|zoomin|pixelize|circleopen",'
        ' "transition_seconds": 0.15,'
        ' "source": "recording|replay|auto"}}>],',
        '  "output_plan": {"bgm_volume": 0.55,'
        ' "game_volume": 0.90, "beat_pulse": 0.5,'
        ' "reason": "理由"},',
        f'  "total_pass_budget": {n + 4},',
        '  "group_pairs": [[<束ねる候補ペアの番号2件>], ...],'
        '  "shot_groups": [{"kill_positions": [<連続する'
        'kill_order位置>], "emphasis_positions": [<強調する'
        '位置>], "reason": "同じ戦闘として束ねる理由"}],',
        f'  "dominant_color_plan": [<支配色 x{n}件>],',
        '  "base_grade": {"lut": "warm|greencut|sun|haze", '
        '"dominant_family": [<ベース色1〜2件>], '
        '"saturation": 1.08, "contrast": 1.08, '
        '"reason": "全体の色味の理由"},',
        '  "finale_style": '
        '"climax|lingering|hero_hold|pull_back_fade",',
        '  "neg_profile": ["neg_no_shake", "neg_no_flash", '
        '"neg_no_kill_text", "neg_no_fullscreen_blur"],',
        "  （neg_profileは必須宣言。上はjanetto型の例で、"
        "使う姿勢に合わせて選ぶ。空リスト[]も正当だが、"
        "欄自体を省略すると不可）",
        '  "reason": "全体の構成理由を日本語で"',
        "}",
        "- edit_planはkill_orderと同じ個数・同じ順番。"
        "transition_seconds 0〜0.15。fade_in 0〜1.5、"
        "fade_out 0.3〜2.5、bgm_volume 0.25〜0.90、"
        "game_volume 0.20〜1.30、beat_pulse 0〜1",
    ]
    return "\n".join(l for l in lines if l)



def shot_music_context(analysis, global_plan, index, n):
    """fix114: measured music facts for one shot (program measures,
    AI judges).  montage_11 per-shot prompts carried no music
    position/energy/section, so every shot got the same
    wide->push_in / orbit_right / zoom_punch answer regardless of
    where it sat in the song.  Returns relative position in the
    chosen segment, mean energy over the shot window, energy
    trend, a measured section label, downbeats inside the shot
    window (seconds from shot start) and the kill moment's
    offset from the nearest downbeat."""
    analysis = analysis if isinstance(analysis, dict) else {}
    gp = global_plan if isinstance(global_plan, dict) else {}
    seg_start = _finite(gp.get("music_start"), 0.0)
    seg_dur = max(0.1, _finite(gp.get("music_duration"), 0.1))
    edit = gp.get("edit_plan") or []
    starts, acc = [], 0.0
    for e in edit:
        starts.append(acc)
        acc += max(0.0, _finite(
            (e or {}).get("shot_duration_seconds"), 0.0)) \
            if isinstance(e, dict) else 0.0
    out_start = starts[index] if index < len(starts) else acc
    erow = edit[index] if index < len(edit) \
        and isinstance(edit[index], dict) else {}
    dur = max(0.1, _finite(erow.get("shot_duration_seconds"), 4.5))
    pre = _finite(erow.get("pre_kill_seconds"), dur * 0.7)
    abs_start = seg_start + out_start
    abs_end = abs_start + dur
    total = max(0.1, _finite(analysis.get("duration"), seg_dur))
    curve = [_finite(v, 0.5)
             for v in (analysis.get("energy_curve") or [])]

    def _energy(t0, t1):
        if not curve:
            return None
        i0 = max(0, int(t0 / total * len(curve)))
        i1 = min(len(curve), max(i0 + 1,
                                 int(t1 / total * len(curve))))
        seg = curve[i0:i1]
        return round(sum(seg) / len(seg), 3) if seg else None

    energy = _energy(abs_start, abs_end)
    e_prev = _energy(abs_start - dur, abs_start)
    e_next = _energy(abs_end, abs_end + dur)
    trend = None
    if energy is not None and e_prev is not None:
        trend = round(energy - e_prev, 3)
    rel = round(min(1.0, max(0.0, out_start / seg_dur)), 3)
    interp = gp.get("music_interpretation") or {}
    climax = interp.get("climax_time") \
        if isinstance(interp, dict) else None
    drop = interp.get("drop_time") \
        if isinstance(interp, dict) else None
    kill_abs = abs_start + pre
    # Section label is a measurement summary (position + energy +
    # AI's own climax/drop marks from Phase 1); how to stage it
    # stays the AI's decision in Phase 2.
    # fix125: section_key is the machine-readable twin of the
    # Japanese label (energy gate + prompt token + log).
    if index == 0:
        section, section_key = "intro（導入）", "intro"
    elif index == n - 1:
        section, section_key = "finale（終盤・余韻）", "outro"
    elif _is_number(climax) and abs(kill_abs - climax) <= dur:
        section, section_key = "climax（山場）", "climax"
    elif _is_number(drop) and abs(kill_abs - drop) <= dur:
        section, section_key = "drop（ドロップ）", "drop"
    elif energy is not None and energy >= 0.70:
        section, section_key = "high（高エネルギー）", "high"
    elif energy is not None and energy <= 0.35:
        section, section_key = "quiet（静かな区間）", "quiet"
    elif trend is not None and trend >= 0.08:
        section, section_key = "build（盛り上がり中）", "build"
    elif trend is not None and trend <= -0.08:
        section, section_key = "afterglow（山場の後）", "afterglow"
    else:
        section, section_key = "mid（中盤）", "mid"
    downbeats = [float(d) for d in (analysis.get("downbeats") or [])
                 if _is_number(d)]
    in_shot = [round(d - abs_start, 2) for d in downbeats
               if abs_start <= d < abs_end]
    kill_db_delta = None
    if downbeats:
        kill_db_delta = round(
            min(downbeats, key=lambda d: abs(d - kill_abs))
            - kill_abs, 3)
    _med = None
    if curve:
        _sorted = sorted(curve)
        _med = round(_sorted[len(_sorted) // 2], 3)
    _climax_dist = (round(climax - kill_abs, 2)
                    if _is_number(climax) else None)
    # fix125: climax distance also in beats (BPM is measured;
    # fall back to the median downbeat interval / 4).
    _bpm = _finite(analysis.get("bpm"), 0.0)
    _beat_s = 60.0 / _bpm if _bpm > 0 else None
    if _beat_s is None and len(downbeats) >= 2:
        _diffs = sorted(b - a for a, b in
                        zip(downbeats, downbeats[1:]) if b > a)
        if _diffs:
            _beat_s = _diffs[len(_diffs) // 2] / 4.0
    _climax_beats = (round(_climax_dist / _beat_s, 2)
                     if _climax_dist is not None and _beat_s
                     else None)
    # fix130 onset-mountain overlap for this shot window:
    # push-in interval should overlap the dense window, not
    # merely land its start on a beat.
    _onset_windows = onset_dense_windows(analysis)
    _onset_overlap = 0.0
    _onset_in_shot = []
    for _w in _onset_windows:
        _ov = max(0.0, min(abs_end, _w["end_s"])
                  - max(abs_start, _w["start_s"]))
        if _ov > 0:
            _onset_overlap += _ov
            _onset_in_shot.append({
                "start_s": round(_w["start_s"] - abs_start, 2),
                "end_s": round(_w["end_s"] - abs_start, 2),
                "density": _w["density"]})
    return {
        "rel_position": rel, "section": section,
        "section_key": section_key,
        # fix125 explicit names the per-shot prompt carries.
        "energy_at": energy,
        "climax_distance_beats": _climax_beats,
        "bpm": round(_bpm, 1) if _bpm > 0 else None,
        "energy_median": _med,
        "energy_vs_median": (round(energy - _med, 3)
                             if energy is not None
                             and _med is not None else None),
        "climax_distance_s": _climax_dist,
        "beat_density": len(in_shot),
        "energy": energy, "energy_prev": e_prev,
        "energy_next": e_next, "energy_trend": trend,
        "downbeats_in_shot_s": in_shot[:12],
        "kill_downbeat_delta_s": kill_db_delta,
        "onset_dense_windows": _onset_windows,
        "onset_dense_in_shot_s": _onset_in_shot,
        "onset_overlap_s": round(_onset_overlap, 2),
        "remaining_shots": max(0, n - index - 1),
        "segment_start_s": round(seg_start, 2),
        "segment_duration_s": round(seg_dur, 2),
        "shot_music_start_s": round(abs_start, 2),
    }


def build_shot_prompt(global_plan, kills, index, prev_choices, analysis=None, progress=None):
    """fix112 Phase 2: one shot's full presentation detail."""
    order = global_plan.get("kill_order") or []
    n = len(order)
    kill_idx = order[index] if index < n else index
    k = kills[kill_idx] if 0 <= kill_idx < len(kills) else {}
    edit = (global_plan.get("edit_plan") or [])
    erow = edit[index] if index < len(edit) else {}
    try:
        from .camera_presets import preset_menu_text, get_preset_names
        preset_options = "  " + "|".join(get_preset_names())  # fix220 trim
        preset_names = "|".join(get_preset_names())
    except ImportError as _exc:
        _except_log("build_shot_preset_import", _exc,
                    once=True)
        preset_options = "  - orbit_right"
        preset_names = "orbit_right"
    # fix220 trim: prev-2 summary compact (was ~250 tokens)
    prev = "; ".join(
        f"shot{j + 1}:{c.get('camera_preset')}/"
        f"{'->'.join(c.get('viewpoint_sequence') or [])}/"
        f"{c.get('kill_effect')}/{c.get('skillshot_color')}/"
        f"{c.get('tier')} tech={c.get('techniques')} "
        f"fast={c.get('speed_ramp_fast')} "
        f"slow={c.get('speed_ramp_slow')}"
        for j, c in enumerate((prev_choices or [])[-2:],
                              start=max(0, len(prev_choices or []) - 2)))
    ctx = shot_music_context(analysis, global_plan, index, n)
    _combos = {}
    for c in prev_choices or []:
        _key = "->".join(c.get("viewpoint_sequence") or [])
        if _key:
            _combos[_key] = _combos.get(_key, 0) + 1
    _combo_note = ", ".join(
        f"{k}x{v}" for k, v in sorted(_combos.items()))
    _used_db = sorted({c.get("distance_band")
                       for c in prev_choices or []
                       if c.get("distance_band")})
    _used_pb = sorted({c.get("pitch_band")
                       for c in prev_choices or []
                       if c.get("pitch_band")})
    _prev_band = (prev_choices[-1] if prev_choices else {})
    role = ("opening" if index == 0 else
            "finale（最後。一番強いキル、hot必須、余韻長め）"
            if index == n - 1 else "中盤")
    _neg_profile = global_plan.get("neg_profile") or []
    _banned = (neg_banned_techniques(_neg_profile)
               | PRESENTATION_EXCLUDED_TECHNIQUES)
    _no_shake = "neg_no_shake" in _neg_profile
    _no_fx = "neg_no_extra_fx" in _neg_profile
    _no_flash = "neg_no_flash" in _neg_profile
    # fix148: the shot prompt showed dominant_color from the
    # edit_plan row, which never carries that field, so the AI
    # was told "match the allocation" without ever seeing the
    # allocated value (montage_33 shot-010 plan=mono, AI kept
    # answering dominant_color=cyan copied from skillshot_color
    # for 5 attempts and hard-stopped).  Show the exact
    # dominant_color_plan[index] value the gate checks.
    _alloc_colours, _acp, _acd = normalize_dominant_color_plan(
        global_plan.get("dominant_color_plan"), n)
    _alloc_colour = (_alloc_colours[index]
                     if _alloc_colours
                     and index < len(_alloc_colours) else None)
    # fix221: template candidate lists must obey the
    # declared neg too (review A-3): shake primaries and
    # emphasis_primary=shake under neg_no_shake were a
    # guaranteed neg_conflict when copied.
    _ckm_primaries = (
        "cam_hold_still|cam_push_in_fast|cam_push_in_slow|"
        "cam_push_in_after_kill|cam_orbit_reverse|"
        "cam_orbit_accel|cam_hold_angle|cam_crane_up|"
        "cam_crane_down|cam_tilt_up|cam_tilt_down|"
        "cam_pull_back_fast|cam_pull_back_slow|"
        "cam_fov_narrow|cam_fov_wide|cam_follow_lead|"
        "cam_follow_lag|cam_subject_size"
        + ("" if _no_shake else
           "|shake_translate_x|shake_translate_y|"
           "shake_rotate_snap|shake_sway|shake_bass_pulse"))
    _emphasis_options = (
        "push_in|color|blur|glow|none" if _no_shake
        else "push_in|color|shake|blur|glow|none")
    lines = [
        # fix131 Tier1 principles at the head, then the
        # fix130 usage-count table (attempt 0).
        JANETTO_TIER1_COMPACT, "",
        technique_usage_table(prev_choices, banned=_banned), "",
        # fix136 budget: style doc dropped from Phase 2
        # (Tier1 principles + Tier2 + few-shot carry it;
        # full doc stays in Phase 1 global prompt).
        "あなたはLoLモンタージュの演出家です。全演出をあなたが"
        "決め、プログラムは撮影・補間・安全クランプだけ行います。",
        f"# 対象: 全{n}ショット中 {index + 1}番目（{role}）",
        f"- mood: {global_plan.get('mood')}",
        f"- キル: kill@{_finite(k.get('time'), 0.0):.1f}s, "
        f"skillshot={bool(k.get('skillshot'))}, "
        f"multi_kill={max(1, min(99, int(_finite(k.get('multi_kill_count'), 1))))}, "
        f"killer={str(k.get('killer') or '?')[:48]}, "
        f"victim={str(k.get('victim') or '?')[:48]}",
        # fix153 trim: group positions + dominant_color
        # are repeated in the 構成配分 line below.
        f"- 編集計画: "
        f"{ {k: v for k, v in erow.items() if k not in ('group_kill_positions', 'group_emphasis_positions', 'dominant_color')} if isinstance(erow, dict) else erow}",
        f"- 構成配分（全体計画であなたが決めた分）: "
        f"shot_group={erow.get('group_kill_positions') if isinstance(erow, dict) else None} "
        f"emphasis_positions={erow.get('group_emphasis_positions') if isinstance(erow, dict) else None} "
        f"dominant_color={_alloc_colour} "
        f"finale_style={global_plan.get('finale_style')}",
        (f"- 必須: dominant_color=\"{_alloc_colour}\" を配分通り"
         f"そのまま出力（skillshot_colorのコピー禁止、別"
         f"フィールド。monoならtechniquesにcol_noir/"
         f"fx_background_desat/col_bleach_bypassの1つ以上、"
         f"neg禁止分は除く）"
         if _alloc_colour else
         "- dominant_color は全体計画の配分に合わせること"),
        color_base_note(global_plan),
        # fix226: montage_57 far/high + foreground trees +
        # 5.7s/shot. Material only, no pass/fail gate.
        "- fix226:占有15%以上で寄る、木・壁が前景を塞ぐ画角回避、"
        "3.8-5.0秒。camera_jumps最大3"
        "[{trigger:kill/beat/skill_hit/time,offset_s,"
        "transition:cut/blur/flash/whip,yaw_delta_deg,"
        "pitch_deg,dist_mult}]"
        "既定cut別角度、whip連続明示時のみ、無し[]",
        # fix168: per-shot saturation/contrast choices get
        # the same numeric gap material (AI judgment only).
        # fix233: duplicate colour-base line dropped
        # (color_base_note above states it; budget).
        _CHAMPION_MATERIAL_TEXT,
        camera_allocation_material(prev_choices, index, n),
        camera_direction_material(
            k, index, n, erow, ctx,
            prev_kill=(kills[order[index - 1]]
                       if index > 0 and index - 1 < len(order)
                       and 0 <= order[index - 1] < len(kills)
                       else None)),
        fix238_material(prev_choices, index, n),
        f"- 音楽文脈（実測。判断はあなた）: 区間内位置"
        f"{ctx['rel_position']:.0%}、セクション={ctx['section']}、"
        f"エネルギー={ctx['energy']}（前={ctx['energy_prev']} "
        f"次={ctx['energy_next']} 変化={ctx['energy_trend']}）、"
        f"ショット内ダウンビート={ctx['downbeats_in_shot_s']}秒、"
        f"キルの最寄りダウンビート差={ctx['kill_downbeat_delta_s']}秒、"
        f"中央値比エネルギー={ctx['energy_vs_median']}、"
        f"山場まで={ctx['climax_distance_s']}秒、"
        f"残り{ctx['remaining_shots']}ショット "
        # fix153 trim: section/trend/climax already above.
        f"[section_key={ctx['section_key']} "
        f"energy_at={ctx['energy_at']} "
        f"energy_trend={ctx['energy_trend']} "
        f"climax_distance_beats={ctx['climax_distance_beats']} "
        f"onset_overlap_s={ctx['onset_overlap_s']} "
        f"onset_dense_in_shot_s={ctx['onset_dense_in_shot_s']}]",
        "- エネルギー整合: climax/dropでquiet・emphasis<0.4禁止、"
        "quiet/introでhot+emphasis>0.85禁止、finaleはhot必須。"
        "高=寄る・強く、低=引く・控えめ。全ショット同じ強さに"
        "しない。pitch25〜65（山場25-35、導入/余韻55-65、"
        "通常40-48、42前後に固めない）",
        f"- 使用済みviewpoint組み合わせ: {_combo_note or 'なし'}。"
        "同じ組み合わせの連続・全体の偏りは避けること",
        f"- 前ショットまでの選択: {prev or 'なし'}",
        f"- バンド: distance使用済み={_used_db} pitch={_used_pb} "
        f"前={_prev_band.get('distance_band')}/"
        f"{_prev_band.get('pitch_band')}。両bandとも全体2種以上、"
        "3連続同じ禁止、height_transition全none禁止",
        "- capture_passes: 撮るパターン1〜3件（山場/フィナーレは"
        "2件以上、うち1件distance_band=close）。実行数値: "
        "distance close0.88/mid1.10/far1.27、pitch low30/mid42/"
        "high57度",
        tier2_candidates(ctx['section_key']),
        f"- 全体neg_profile（あなたが全体計画で宣言済み）: "
        f"{global_plan.get('neg_profile')}。このショット個別の"
        "抑制はneg（最大4個、techniques上限6とは別枠）で"
        "追加宣言できる。有効宣言=和集合、矛盾は名前付き訂正",
        # fix139 budget: compact neg line in shot prompt
        # (full catalog text stays in the global prompt).
        # fix153 trim: short gloss (full text in global).
        "- neg_*（追加宣言可、最大4個）: "
        + "/".join(NEG_TECHNIQUES),
        neg_exclusion_text(_neg_profile),
        # fix221: per-shot neg is declared in the same
        # answer as the numerics, so the template values
        # above must be zeroed by the AI itself when it
        # declares the matching neg (review S-1).
        "- このショットでnegを宣言する場合は対応値を同じ"
        "回答で合わせること: neg_no_flashなら"
        "bloom_opacity=0・flash_brightness=0・kill_effect"
        "flash系禁止、neg_no_shakeならshake=0・シェイク"
        "技法禁止、neg_no_extra_fxならfx_*最大1個"
        "（bloom/flash数値は禁止されない）",
        neg_usage_text(prev_choices, _neg_profile),
        neg_few_shot(index),
        (f"- 宣言済みneg_profileに矛盾するtechnique idは"
         f"カタログから除外済み（{len(_banned)}件）。"
         "カタログに無いidは選ばないこと。"
         + ("shakeは必ず0。" if _no_shake else "")
         + ("fx_*は最大1個まで。"
            if _no_fx else "")
         + ("kill_effectにflash/bloom_burst/"
            "monochrome_flashは選ばない。" if _no_flash
            else "")),
        featured_catalog_text(
            prev_choices, banned=_banned,
            section_key=ctx['section_key'], index=index,
            energy=ctx.get('energy_at') or 0.5,
            progress=progress,
            skillshot=bool(k.get('skillshot')),
            multi_kill=max(1, min(99, int(_finite(
                k.get('multi_kill_count'), 1))))),
        (lambda _prims: (
            "- キル時カメラprimary使用回数: "
            + (", ".join(f"{k}x{v}" for k, v in
                         sorted(_prims.items(),
                                key=lambda kv: -kv[1]))
               or "なし")
            + "。直前2shotと同じprimaryを続けない、全体で"
            "同じprimaryが半分を超えない、unique>=3を"
            "目指すこと（最終判断はあなた）"))(
            {p: sum(1 for c in (prev_choices or [])
                    if ((c.get("camera_kill_moment") or {})
                        .get("primary_technique")) == p)
             for p in {(c.get("camera_kill_moment") or {})
                       .get("primary_technique")
                       for c in (prev_choices or [])} if p}),
        # fix149: state the measured diversity state and the
        # unused eligible dictionary up front.  montage_33
        # chose kill_effect=none 10/10 under the abstract
        # "3 kinds overall" line; none is not a kind.
        (lambda _kinds, _cols, _combos: (
            "- 多様性（実測）: kill_effect現在"
            f"{len(_kinds)}種{sorted(_kinds)}（noneは種外。"
            "全none可、使うなら全体2種以上）。未使用kill_effect: "
            f"{eligible_kill_effects(_neg_profile, _kinds)}。"
            f"skillshot_color{len(_cols)}種{sorted(_cols)}、"
            f"viewpoint組み合わせ{len(_combos)}種。全体条件"
            "（色2種以上・組み合わせ3種以上/4連続禁止・スロー"
            "3割以上・preset半分以下/3連続禁止）に残りで届か"
            "なくなる場合はこのショットで未使用値を選ぶ"))(
            {e for c in (prev_choices or [])
             for e in _row_effect_kinds(c)},
            {c.get("skillshot_color")
             for c in (prev_choices or [])
             if c.get("skillshot_color")},
            {_row_combo(c) for c in (prev_choices or [])
             if _row_combo(c)}),
        diversity_allocation_note(prev_choices, index, n),
        catalog_use_note(prev_choices, _neg_profile),
        "- 系統多様性: 系統4種以上、同じ系統/id3連続禁止、"
        "light系kill_effect半分以下、cam_orbit_sweep3割以下、"
        "キル時カメラunique4種以上・hold比率0.4以下",
        "- techniquesは2-6個。未知id・7個以上・kill_effect"
        "変換id3個以上・衝突ペアは名前付き訂正になる。"
        "skillshot=0でもスキル系techniqueは選んでよい",
        (f"- 使用禁止（前ショットと同じ値）: "
         f"camera_preset={prev_choices[-1].get('camera_preset')}, "
         f"kill_effect={prev_choices[-1].get('kill_effect')}, "
         f"skillshot_color={prev_choices[-1].get('skillshot_color')}, "
         f"viewpoint_sequence="
         f"{prev_choices[-1].get('viewpoint_sequence')}"
         "。これらは必ず別の値を選ぶこと"
         if prev_choices else "- 多様性を意識すること"),
        "- 速度: fast calm1.00〜1.02/drive1.06〜1.09/"
        "surge1.10〜1.12、slow shallow0.75〜0.85/deep0.50〜0.65。"
        "slow_usage判定はspeed_ramp_slow<=0.65か"
        "spd_slow_killのみ（shallowは数えられない）。"
        "全ショット等速にせずキル前加速→キル瞬間スローの落差。"
        "例(コピー禁止): quiet1.01/0.80、climax1.11/0.58+"
        "spd_slow_kill。neg_no_shakeでもスロー可",
        "- motion_blur通常none/low、山場だけmedium/strong。"
        "shake0〜1.5、cam_hold_stillも正当",
        "- 構成必須: subject_occupancy_target_pct（画面高比%、"
        "ワイド6/追走10/山場18/ヒーロー35目安）、emphasis_primary"
        "（キル強調は原則1系統だけ）、dominant_color（配分通り）、"
        "push_in_rate_pct_per_s（寄るなら+20〜35、他は0）、"
        "push_in_duration_s1〜2.5、pull_back_after_push（基本true）",
        FIX218_GUIDANCE,
        "- 占有率と俯角連動: 6%→pitch約55、18%→30、35%→20。"
        "distance_multも合わせる（6%≈1.35/18%≈0.94）",
        "",
        "# カメラプリセット",
        preset_options,
        "",
        "# 出力形式（JSONのみ。shotsは1件だけ）",
        '{"shots": [{',
        '  "tier": "quiet|medium|hot",',
        '  "lut": "warm|greencut|sun|haze",',
        f'  "camera_preset": "{preset_names}",',
        '  "camera_distance_mult": 1.25,',
        '  "camera_yaw_offset_deg": 0,',
        '  "camera_base_yaw_deg": 0,',
        '  "camera_pitch_deg": 34,',
        '  "camera_track_target": "protagonist|victim|midpoint",',
        '  "target_focus": {"killer": 0.7, "victim": 0.3},',
        '  "target_focus_fallback": "killer_only|victim_only|raise",',
        '  "punch_strength": 0.10,',
        '  "transition_in": "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|dissolve|zoomin|pixelize|circleopen",',
        '  "speed_ramp_fast": 1.08,',
        '  "speed_ramp_slow": 0.60,',
        '  "skillshot_color": "gold|violet|cyan|orange|red",',
        '  "skillshot_emphasis": 0.7,',
        '      "effect_enhance_strength": 0.7,',
        '      "effect_enhance_window_before": 0.15,',
        '      "effect_enhance_window_after": 0.35,',
        '  "skillshot_timing": "pre_kill|kill|post_kill",',
        '  "saturation": 1.08,',
        '  "contrast": 1.08,',
        # fix221: neg_no_extra_fx caps fx_* at 1 only; it
        # does not ban bloom/flash numerics (review A-1).
        f'  "bloom_opacity": '
        f'{0 if _no_flash else 0.16},',
        f'  "shake": {0 if _no_shake else 0.8},',
        '  "shake_intensity": "weak|medium|strong",',
        f'  "flash_brightness": '
        f'{0 if _no_flash else 0.15},',
        '  "cinema_bar_fraction": 0.06,',
        '  "viewpoint_sequence": ["wide_establish", "push_in"],',
        '  "camera_jumps": [],',
        ('  "kill_effect": "zoom_punch|ca_pulse|edge_pop|'
         'radial_blur|none",' if _no_flash else
         '  "kill_effect": "flash|ca_pulse|bloom_burst|zoom_punch|lens_barrel|lens_pincushion|edge_pop|monochrome_flash|color_invert|light_streak|afterimage|radial_blur|perspective_tilt|rotate_tilt|none",'),
        '  "beat_effect": "none|camera_pulse|effect_pulse|both",',
        '  "camera_mode": "preset|free",',
        '  "camera_keyframes": [{"beat_offset": 0, "yaw": 0,'
        ' "pitch": 52, "dist": 2100, "easing": "smoothstep"},'
        ' {"beat_offset": 8, "yaw": 20, "pitch": 30,'
        ' "dist": 1500, "easing": "ease_in_out"}],',
        '  "motion_blur": "none|low|medium|strong",',
        '  "distance_band": "close|mid|far",',
        '  "pitch_band": "low|mid|high",',
        '  "height_transition": "none|rising|falling",',
        '  "capture_passes": [{"preset": "push_in",'
        ' "distance_band": "close", "pitch_band": "low"}],',
        '  "techniques": ["<camera系id>", "<appearance系id>",'
        ' "<color/audio系id>"],',
        '  "neg": ["<neg_* id、最大4個。無ければ空リスト>"],',
        '  "camera_kill_moment": {"primary_technique": "'
        + _ckm_primaries + '",',
        ' "secondary_technique": null,'
        ' "intensity": "weak|medium|strong",'
        ' "timing": "before|at|after"},',
        '  "subject_occupancy_target_pct": 10,',
        '  "emphasis_primary": "' + _emphasis_options + '",',
        '  "dominant_color": '
        '"gold|violet|cyan|orange|red|teal|white|mono",',
        _fix218_schema('  '),
        '  "push_in_rate_pct_per_s": 25,',
        '  "push_in_duration_s": 1.8,',
        '  "push_in_curve": "accelerate|ease_in|ease_out|ease_in_out|smoothstep|linear",',
        '  "pull_back_after_push": true,',
        '  "reason": "演出理由を日本語1文40字以内"',
        "}]}",
        "- 出力順: 必須フィールドを先に、reasonは最後"
        "（省略可・40字以内）。JSONを途中で切らないこと",
        "- 全フィールド必須。範囲: distance_mult0.75-1.35 "
        "pitch25-65 yaw-30-30 saturation0.95-1.15 "
        + ("contrast0.98-1.12 bloom=0 flash=0 "
           if _no_flash else
           "contrast0.98-1.12 bloom0.05-0.22 flash0.05-0.20 ")
        + "cinema_bar0-0.15 punch0.04-0.30 emphasis0-1"
        "（山場0.8-1.0/静か0.2-0.5）",
        "- viewpoint_sequence1-3個。camera_mode=free時のみ"
        "camera_keyframes2-8件。openingはmedium基本、"
        "finaleはhot必須",
        "- target_focus_fallback: raise単独は全体停止。"
        "通常は[\"killer_only\",\"victim_only\"]等の"
        "優先順位リストにすること",
    ]
    return "\n".join(l for l in lines if l)


def _unload_ollama(model, url):
    """fix112: unload director after split inference (VRAM)."""
    try:
        req = urllib.request.Request(
            f"{str(url).rstrip('/')}/api/generate",
            data=json.dumps({"model": model, "prompt": "",
                             "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            r.read(100000)
    except Exception as _exc:
        # director may stay resident into critic/render
        _except_log("ollama_unload_failed", _exc)


def _global_correction_hint(result, n):
    """fix126: concrete, copyable correction for the global plan.

    montage_22 failed 3 retries on kill_order_reasons structure
    and a climax_time outside the chosen segment: abstract
    instructions were not enough for the local model.  Hand back
    the AI's own previous kill_order as a skeleton (kill_index
    prefilled by position, role slots labelled) and the numeric
    segment bounds its climax/drop must fall inside.  Roles,
    reasons and the exact times stay the AI's decision."""
    result = result if isinstance(result, dict) else {}
    order = [int(i) for i in (result.get("kill_order") or [])
             if isinstance(i, (int, float))
             and not isinstance(i, bool)]
    if len(order) != n:
        order = list(range(n))
    slots = []
    for i, ki in enumerate(order):
        if i == 0:
            role = "intro"
        elif i == n - 1:
            role = "outro"
        else:
            role = "build|drop|climaxのどれか"
        slots.append(
            f'{{"kill_index": {ki}, "role": "{role}", '
            f'"reason": "理由を書く"}}')
    hint = ("\nkill_order_reasonsは次の骨格のrole/reasonを"
            "埋めて返すこと（kill_indexはこのまま、"
            "途中の1件以上はclimax）: ["
            + ", ".join(slots) + "]。")
    # fix132: montage_27 dropped neg_profile on all 5
    # attempts (the global output format had no neg_profile
    # line) and wrote kill numbers into kill_positions.
    # Hand back copyable skeletons for both, plus the valid
    # transition_in vocabulary (edit_plan[8] was invalid on
    # attempts 0-2).
    hint += (
        "\nneg_profile欄を必ず入れること。形の例: "
        '\"neg_profile\": [\"neg_no_shake\", '
        '\"neg_no_flash\", \"neg_no_kill_text\", '
        '\"neg_no_fullscreen_blur\"]（最大4個）'
        "（姿勢に合わせて選び直してよい。空リスト[]も"
        "正当だが欄の省略は不可）。")
    hint += (
        "\nshot_groupsのkill_positionsはキル候補の番号"
        "ではなくkill_orderの位置0〜"
        f"{max(0, n - 1)}を昇順の連続グループに分けた"
        f"もの。形の例: {_shot_groups_example(n)}"
        "（各グループのemphasis_positionsも同じ位置の"
        "数字）。全位置をちょうど1回ずつ使うこと。"
        "kill_orderの並び通りのキル候補番号で"
        "グループ分けしても受理する。")
    hint += (
        "\nedit_planのtransition_inは最後のショットも含め"
        "cut|fade|fadeblack|fadewhite|wipeleft|wiperight|"
        "dissolve|zoomin|pixelize|circleopenのどれか"
        "（noneは不可）。neg_profileにneg_no_xfadeが"
        "あるなら全件 transition_in=\"cut\" かつ "
        "transition_seconds=0 にすること"
        "（0.05超は矛盾）。")
    # fix198: name the exact required allocation for each
    # infeasible group (abstract "増やすか単独shotに" made
    # the AI retry 8.5->9.5s against a 10.1s requirement).
    _kills_hint = result.get("_kills_for_hint") or []
    for prob in group_feasibility_problems(result, _kills_hint):
        hint += ("\n" + prob + "。このグループを束ねるなら"
                 "member各件のshot_duration_secondsを増やして"
                 "合計が必要秒数以上になるよう具体的に書き直す"
                 "こと（少し増やすだけでは不足）。届かないなら"
                 "そのペアをgroup_pairsから外して単独shotに"
                 "すること。")
    start = result.get("music_start")
    dur = result.get("music_duration")
    if _is_number(start) and _is_number(dur) and dur > 0:
        hint += (f"前回の区間は{start:.1f}〜{start + dur:.1f}秒。"
                 "climax_timeとdrop_timeはこの区間の中の時刻に"
                 "すること。区間を変えるなら、新しい区間の中に"
                 "climax_time/drop_timeが入るよう両方を"
                 "合わせて決めること（曲全体の山の時刻を"
                 "区間外のまま書かない）。")
    return hint


# fix137: DeepSeek P2 micro-ask.  montage_27 run5 had no
# target_player selected, so all 60 kills entered the global
# ask: prompt 12,308->18,166 chars (est 7,293 tokens, budget
# 4,000), kill_order truncated (35/60, 55/60), neg_profile
# missing 4/4, attempt4 JSONDecodeError.  The 4B cannot emit
# a 60-kill plan.  When kills exceed the global ask's
# capacity, the AI first selects the candidate kills in one
# small ask (creative selection stays AI); global/shot asks
# then run on that subset and indices are remapped back.
PRESELECT_THRESHOLD = 15
PRESELECT_MAX = 12
PRESELECT_MIN = 6


def build_preselect_prompt(analysis, kills, cfg):
    total = max(0.0, _finite((analysis or {}).get("duration"), 0.0))
    lines = [
        "あなたはLeague of Legendsモンタージュの演出家です。",
        f"キル候補が{len(kills)}件あります。全体構成を組む前に、"
        f"モンタージュに使うキルを{PRESELECT_MIN}〜{PRESELECT_MAX}件"
        "選んでください。選定はあなたの演出判断です。",
        f"音楽は{total:.1f}秒、BPM"
        f"{_finite((analysis or {}).get('bpm'), 120.0):.0f}。"
        "同じ主人公の連続キル・マルチキル・スキルショット・"
        "試合の山場を優先し、序盤から終盤まで散らすこと。",
        "# キル候補",
    ]
    for i, k in enumerate(kills):
        lines.append(
            f"- {i}: kill@{_finite(k.get('time'), 0.0):.1f}s, "
            f"skillshot={bool(k.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(k.get('multi_kill_count'), 1))))}, "
            f"killer={str(k.get('killer') or '?')[:32]}, "
            f"victim={str(k.get('victim') or '?')[:32]}")
    lines += [
        "# 出力形式（JSONのみ）",
        '{"selected_kills": [<選んだ番号を演出順に>], '
        '"reason": "選定理由を日本語で"}',
        f"selected_killsは{PRESELECT_MIN}〜{PRESELECT_MAX}件、"
        "重複なし、候補番号の範囲内。",
    ]
    return "\n".join(lines)


def _parse_preselect(result, n):
    raw = result.get("selected_kills") if isinstance(result, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for idx in raw:
        if isinstance(idx, bool) or not isinstance(idx, (int, float)):
            continue
        idx = int(idx)
        if 0 <= idx < n and idx not in out:
            out.append(idx)
    return out[:PRESELECT_MAX]


def ask_kill_preselect(analysis, kills, cfg, progress=print):
    """Phase 0 micro-ask; returns selected original indices or []."""
    progress = _safe_progress(progress)
    prompt = build_preselect_prompt(analysis, kills, cfg)
    problems = []
    for attempt in range(3):
        ask_prompt = prompt
        if attempt:
            ask_prompt = prompt + (
                "\n\n# 訂正\n前回の問題: " + "; ".join(problems)
                + f"。selected_killsを{PRESELECT_MIN}〜"
                f"{PRESELECT_MAX}件、重複なしでJSONのみ返してください。")
        try:
            _t0 = time.monotonic()
            result = _ask_ollama(
                ask_prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT,
                num_predict=400, keep_alive="5m",
                temperature=0.85 if attempt else None)
            progress(
                f"  [AI-PROMPT] phase=preselect attempt={attempt} "
                f"chars={prompt_stats(ask_prompt)['chars']} "
                f"elapsed_s={time.monotonic() - _t0:.1f} "
                + prompt_budget_note("global", ask_prompt))
        except Exception as exc:
            problems = [f"preselect inference failed: {exc}"]
            progress(f"  [AI-MASTER] preselect失敗 ({exc})、リトライ")
            continue
        selected = _parse_preselect(result, len(kills))
        if len(selected) >= PRESELECT_MIN:
            progress(
                f"  [AI-MASTER] preselect ok: {len(kills)} kills -> "
                f"{len(selected)} selected {selected}")
            return selected
        problems = [f"selected_killsが{len(selected)}件"
                    f"（{PRESELECT_MIN}件以上必要）"]
        progress("  [AI-MASTER] preselect rejected: "
                 + "; ".join(problems)
                 + (", correction retry" if attempt < 2 else ""))
    return []



def _fx_min_correction_text(problems, neg_profile=None):
    """fix147: when fx_min is named, list concrete eligible
    fx_* ids (impact ring excluded) instead of only saying
    'add an fx_*'; the AI's go-to fx was the excluded ring."""
    if not any("fx_min" in str(p) for p in problems or []):
        return ""
    ids = fx_min_eligible_ids(neg_profile)
    return ("。fx_min必須: techniquesに次のfx_*から正確に1個"
            "含めること（fx_skill_impact_ringは使用禁止）: "
            + "/".join(ids)
            + "。またはkill_effectをnone以外にすること。")


MONO_TECHNIQUE_IDS = ("col_noir", "fx_background_desat",
                      "fx_monochrome_flash",
                      "col_bleach_bypass")


def _dominant_color_correction_text(problems, neg_profile=None):
    """fix148: name the exact required dominant_color value.

    montage_33 shot-010 burned 5 attempts on plan=mono vs
    shot=cyan: the correction only said "match the allocation"
    while the diversity hint said dominant must equal
    skillshot_color, so the AI kept copying cyan.  State the
    exact string to output and that skillshot_color is a
    separate field (mono/teal/white are not skillshot colours).
    The program does not choose: the allocation is the AI's own
    global plan, this only makes it copyable."""
    import re as _re
    for p in problems or []:
        m = _re.search(
            r"dominant_color_plan_mismatch:plan=([a-z]+),shot=",
            str(p))
        if m:
            plan = m.group(1)
            _banned = neg_banned_techniques(neg_profile or [])
            _mono_ids = [t for t in MONO_TECHNIQUE_IDS
                         if t not in _banned
                         and t not in
                         PRESENTATION_EXCLUDED_TECHNIQUES]
            extra = ("。mono の実現方法: techniques に "
                     + " / ".join(_mono_ids)
                     + " のいずれか1つ以上を含めること"
                     if plan == "mono" and _mono_ids else "")
            return (f"。dominant_color必須: "
                    f'dominant_color="{plan}" を正確にそのまま'
                    f"出力すること（全体計画の配分。skillshot_color"
                    f"のコピー禁止、skillshot_color は別に選んでよい"
                    f"{extra}）")
    return ""


def ask_ai_master_plan(analysis, kills, cfg, progress=print):
    """Ask the AI to direct everything (fix112 split inference).

    Phase 1 global: music segment + ALL kills order + edit/output
    plan.  Phase 2: per-shot detail, one call per shot with the
    previous choices as diversity context.  montage_10 proved a
    single 13-shot JSON truncates kill_order to 5; the split is
    what lets the AI actually direct every kill.  Missing/invalid
    AI decisions get named correction retries, then AI failure
    (None; the ai_required main path stops, no rule fallback).
    """
    progress = _safe_progress(progress)
    _set_last_ai_master_error("")
    cfg = cfg if isinstance(cfg, dict) else {}
    _fallback_note = "" if cfg.get("ai_required") else ", using rules"
    if not AI_DIRECTOR_ENABLED or not cfg.get("ai_director", True):
        progress(f"  [AI-MASTER] disabled{_fallback_note}")
        return None
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    if not kills:
        return None
    n = len(kills)
    _orig_indices = None
    _all_kills = kills
    if n > PRESELECT_THRESHOLD:
        _selected = ask_kill_preselect(analysis, kills, cfg, progress)
        if not _selected:
            _set_last_ai_master_error(
                "kill preselect failed after retries")
            progress("  [AI-MASTER] preselect失敗のため中止"
                     f"{_fallback_note}")
            _unload_ollama(AI_MODEL, OLLAMA_URL)
            return None
        _orig_indices = _selected
        kills = [kills[i] for i in _selected]
        n = len(kills)
    # fix149: skillshot colour diversity only applies with
    # >=2 skillshot kills (0-1 cannot owe colour variety).
    _skillshot_count = sum(
        1 for k in kills if k.get("skillshot"))
    try:
        # fix221: key carries every input that can change
        # the direction (review W-18): music energy/beats
        # summary, killer/victim identity, preselect
        # indices.  Same key drives plan cache + per-shot
        # checkpoint, so an input change invalidates both.
        _an221 = analysis if isinstance(analysis, dict) else {}
        key = _cache_key({"master": {
            "duration": _finite(_an221.get("duration"), 0.0),
            "bpm": _finite(_an221.get("bpm"), 0.0),
            "energy": _summarize_energy(
                _an221.get("energy_curve") or [], 24),
            "downbeats": [round(_finite(d, 0.0), 2)
                          for d in (_an221.get("downbeats")
                                    or [])[:80]],
            "kills": [[_finite(k.get("time"), 0.0),
                       bool(k.get("skillshot")),
                       int(_finite(k.get("multi_kill_count"), 1)),
                       str(k.get("killer") or "")[:48],
                       str(k.get("victim") or "")[:48]]
                      for k in kills],
            "preselected": _orig_indices,
            "target": str(cfg.get("target_duration_seconds")),
        }})
        cached = _cache_get(key)
        if cached:
            plan = validate_master_plan(cached, analysis, kills, cfg)
            if plan:
                missing = missing_required_ai_fields(
                    cached, len(plan["kill_order"]),
                    allow_derived_camera_kill_moment=True) \
                    + missing_master_fields(
                        cached, len(plan["kill_order"]))
                if sorted(plan["kill_order"]) != list(range(n)):
                    missing.append("kill_order_all_kills")
                _f = segment_fill(cached)
                if _f is None or not (0.90 <= _f <= 1.02):
                    missing.append(f"segment_fill={_f}")
                # fix149 audit: cached plans bypassed the
                # camera diversity hard gate (only required /
                # master fields were rechecked), so a cached
                # all-none kill_effect plan could ship again.
                _cgate, _coff = camera_diversity_hard_gate(
                    cached.get("shots") or [],
                    skillshot_count=_skillshot_count)
                missing += [f"camera_gate:{x}" for x in _cgate]
                # fix217: verify + log the cached segment;
                # a soft music-peak miss does not reject the
                # cache (it was re-questioned/WARN-accepted
                # when first chosen; rejecting would burn a
                # full re-ask every run).  AI judgment kept.
                progress(music_peak_log_line(
                    plan.get("music_peak_verification"),
                    plan.get("music_segment_shifts"),
                    attempt="cache"))
                _cache_peak = music_peak_problems(
                    plan.get("music_peak_verification"))
                if _cache_peak:
                    progress(
                        "  [MUSIC-PEAK] WARN accept cached "
                        "AI judgment: "
                        + "; ".join(_cache_peak))
                # fix232: a cached warn-accepted plan must
                # not be rejected (full re-ask) for the
                # same executable presentation fields.
                missing, _warn232 = \
                    classify_validation_problems(missing)
                if _warn232:
                    progress(
                        "  [VALIDATION-WARN-ACCEPT] cache "
                        f"problems={_warn232[:8]} (fix232)")
                if not missing:
                    progress(f"  [AI-MASTER] cache hit (key={key})")
                    return plan
                progress(
                    "  [AI-MASTER] cache rejected ("
                    f"{', '.join(missing[:8])}), re-asking AI")
        # fix221: per-shot checkpoint resume.  A matching
        # checkpoint restores the AI's own global plan and
        # every finished shot; only unfinished shots are
        # asked again.  Invalid restored rows discard the
        # checkpoint (named log, full re-ask).
        _ckpt221 = _checkpoint_get(key)
        _ckpt_global = None
        _ckpt_shots = []
        _ckpt_bad237 = set()
        if _ckpt221:
            _g = _ckpt221.get("global_result")
            _sh = _ckpt221.get("shots")
            if isinstance(_g, dict) and isinstance(_sh, list) \
                    and len(_sh) <= n and all(
                        isinstance(r, dict) for r in _sh):
                _bad221 = []
                _bad_idx237 = {}
                for _i221, _r221 in enumerate(_sh):
                    # fix232: warn-accepted rows (executable
                    # presentation fields missing) must
                    # resume, not discard the checkpoint.
                    _hard221, _warn221 = \
                        classify_validation_problems(
                            relabel_shot_problems([
                                x for x in
                                missing_required_ai_fields(
                                    {"shots": [_r221]}, 1,
                                    allow_derived_camera_kill_moment=True,
                                    neg_profile=_g.get(
                                        "neg_profile"))
                                if ":technique_conflict:"
                                not in x], _i221 + 1),
                            current_shot=_i221 + 1)
                    _bad221 += _hard221
                    if _hard221:
                        _bad_idx237[_i221] = _hard221
                    if _warn221:
                        progress(
                            "  [VALIDATION-WARN-ACCEPT] "
                            f"checkpoint shot-{_i221 + 1:03d} "
                            f"problems={_warn221[:6]} "
                            "(fix232)")
                if _bad221:
                    # fix237: do not discard the whole
                    # checkpoint (montage_59 shot-002 had
                    # no camera_track_target after a warn
                    # accept; every other shot was valid).
                    # Keep global + valid shots and re-
                    # judge only the hard-problem shots
                    # in the per-shot loop below.
                    _ckpt_global = _g
                    _ckpt_shots = copy.deepcopy(_sh)
                    _ckpt_bad237 = set(_bad_idx237)
                    progress(
                        "  [AI-CHECKPOINT] rejudge only "
                        f"shots={sorted(i + 1 for i in _ckpt_bad237)} "
                        f"reused={len(_sh) - len(_ckpt_bad237)}"
                        f"/{len(_sh)} problems={_bad221[:4]} "
                        "(fix237)")
                else:
                    _ckpt_global = _g
                    _ckpt_shots = copy.deepcopy(_sh)
                    progress(
                        "  [AI-CHECKPOINT] resume "
                        f"reused_shots={len(_ckpt_shots)}/{n} "
                        "global=reused (same determining "
                        "inputs; AI answers reused, not "
                        "program-completed)")
        # ---- Phase 1: global ----
        prompt = build_global_prompt(analysis, kills, cfg)
        progress(f"  [AI-MASTER] asking {AI_MODEL} global plan "
                 f"(all {n} kills, music segment, edit plan)...")
        result = copy.deepcopy(_ckpt_global) \
            if _ckpt_global else None
        problems = []
        order = []
        if _ckpt_global:
            for _idx221 in result.get("kill_order") or []:
                if isinstance(_idx221, (int, float)) \
                        and not isinstance(_idx221, bool) \
                        and 0 <= int(_idx221) < n \
                        and int(_idx221) not in order:
                    order.append(int(_idx221))
            if len(order) != n:
                # checkpoint global does not cover this
                # kill set: discard and ask fresh.
                progress(
                    "  [AI-CHECKPOINT] discard: kill_order "
                    f"{len(order)}/{n}")
                _ckpt_global = None
                _ckpt_shots = []
                result = None
                order = []
        _neg_gate_retries = 0
        _best_global = None  # (n_problems, result)
        # fix146 speed: global is 1 attempt + 1 named
        # correction re-question (montage_32 burned 4 attempts
        # ~177s on dominant-colour gate alone).  Hard-gate
        # problems only; still invalid after the re-question
        # stops via the paths below (no rule fallback).
        # fix149 audit: a third attempt runs ONLY when the
        # problem count is strictly decreasing (the run stops
        # otherwise anyway); a flat count stops at 2 as before.
        _global_problem_counts = []
        for attempt in (range(3) if not _ckpt_global
                        else range(0)):
            if attempt == 2 and not (
                    len(_global_problem_counts) >= 2
                    and _global_problem_counts[-1]
                    < _global_problem_counts[0]):
                break
            ask_prompt = prompt
            # fix202: after an inference failure (timeout/empty)
            # result is None; building the correction prompt
            # with dict(result) raised TypeError and killed
            # montage_48 attempt2.  Retry plain; correction
            # prompt only when a real AI result exists.
            if attempt and isinstance(result, dict):
                ask_prompt = prompt + (
                    "\n\n# 訂正\n前回の全体計画の問題: "
                    + "; ".join(problems[:10])
                    + f"。kill_orderには0〜{n - 1}の全{n}件を"
                    "重複なく並べ、kill_order_reasonsも同じ個数・"
                    "順番でrole(intro/build/drop/climax/outro)と"
                    "reasonを全件付け、edit_planも同じ個数・順番で返し、"
                    "shot_duration_seconds合計がmusic_durationの"
                    "90〜102%に収まるよう区間長と配分を一致させて"
                    "ください。neg_profile（使わない技法neg_*の"
                    "宣言、最大4個、空リスト可）も必須です。"
                    "JSONのみ。"
                    + _global_correction_hint(dict(result, _kills_for_hint=kills), n))
            try:
                _t0 = time.monotonic()
                result = _ask_ollama(
                    ask_prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT,
                    num_predict=2200, keep_alive="5m",
                    temperature=0.85 if attempt else None)
                progress(
                    f"  [AI-PROMPT] phase=global attempt={attempt} "
                    f"chars={prompt_stats(ask_prompt)['chars']} "
                    f"elapsed_s={time.monotonic() - _t0:.1f} "
                    + prompt_budget_note("global",
                                         ask_prompt))
            except Exception as exc:
                progress(f"  [AI-MASTER] global失敗 "
                         f"({type(exc).__name__}: {exc})、リトライ")
                if attempt >= 2:
                    raise RuntimeError(
                        "AI全体計画タイムアウト/取得失敗: "
                        f"{type(exc).__name__}: {exc} "
                        "(AI必須のためfallbackでは作りません)"
                    ) from exc
                result = None
                problems = [f"global inference failed: {exc}"]
                continue
            if not isinstance(result, dict) or not result:
                # fix202: empty AI answer = inference failure,
                # named retry, never TypeError downstream.
                progress("  [AI-MASTER] global空応答、リトライ")
                if attempt >= 2:
                    raise RuntimeError(
                        "AI全体計画 空応答 (AI必須のため"
                        "fallbackでは作りません)")
                result = None
                problems = ["global empty response"]
                continue
            problems = []
            order_raw = result.get("kill_order") \
                if isinstance(result, dict) else None
            order = []
            if isinstance(order_raw, list):
                for idx in order_raw:
                    if isinstance(idx, bool) or not isinstance(
                            idx, (int, float)):
                        continue
                    if 0 <= int(idx) < n and int(idx) not in order:
                        order.append(int(idx))
            # fix140: AI group_pairs -> valid partition;
            # grouping notation can no longer reject global.
            if isinstance(result, dict) and (
                    "group_pairs" in result):
                _gg, _gacts = groups_from_group_pairs(
                    result, kills)
                if _gg is not None:
                    result["shot_groups"] = _gg
                    progress(
                        "  [GROUP-PAIRS] chosen="
                        f"{result.get('group_pairs')} "
                        f"groups={len(_gg)} actions={_gacts}")
            missing_kills = [i for i in range(n) if i not in order]
            if missing_kills:
                problems.append(
                    f"kill_orderに不足 {missing_kills} "
                    f"({len(order)}/{n}件しかない)")
            problems += missing_master_fields(result, n)
            problems += group_feasibility_problems(
                result, kills)
            # fix212: same scene in >=3 windows is a named
            # re-question (diversity-gate type), then
            # WARN-accept below; never a silent drop/merge.
            _scene_probs = scene_repeat_problems(
                result, kills)
            problems += _scene_probs
            progress(
                "  [SCENE-REPEAT] metrics="
                f"{scene_repeat_metrics(result, kills)}")
            _neg_gate_retries += sum(
                1 for p in problems
                if "neg_" in p or p == "neg_profile")
            # fix112 measured: the 4B cannot do fill arithmetic
            # (fill 1.88/1.45/2.04 over 3 attempts).  Segment
            # length is still the AI's call via its per-shot
            # durations; aligning music_duration to their exact
            # sum is program arithmetic, not a creative default.
            _f = segment_fill(result)
            if _f is not None and isinstance(result, dict):
                _dur = _finite(result.get("music_duration"), 0.0)
                _total_music = max(0.0, _finite(
                    (analysis or {}).get("duration"), 0.0))
                _aligned = round(_dur * _f, 3)
                if 0 < _aligned <= _total_music:
                    if _finite(result.get("music_start"), 0.0) \
                            + _aligned > _total_music:
                        result["music_start"] = round(
                            _total_music - _aligned, 3)
                    result["music_duration"] = _aligned
                    progress(
                        f"  [AI-MASTER] segment aligned: "
                        f"fill={_f} duration {_dur:.1f}->"
                        f"{_aligned:.1f}s (= edit_plan sum)")
            plan_probe = validate_master_plan(
                result, analysis, kills, cfg)
            if plan_probe is None:
                problems.append("music_start/music_duration不正")
            else:
                # fix217: post-shift (snap/phrase/fill)
                # music verification; named re-question on
                # peak miss / bottom-decile percentile,
                # WARN-accept after re-question below.
                progress(music_peak_log_line(
                    plan_probe.get(
                        "music_peak_verification"),
                    plan_probe.get("music_segment_shifts"),
                    attempt=attempt))
                problems += music_peak_problems(
                    plan_probe.get(
                        "music_peak_verification"))
                if _music_mismatch(plan_probe):
                    problems.append(
                        _music_mismatch(plan_probe))
            if isinstance(result, dict) and (
                    _best_global is None
                    or len(problems) < _best_global[0]):
                import copy as _copy
                _best_global = (len(problems),
                                _copy.deepcopy(result),
                                list(problems))
            _global_problem_counts.append(len(problems))
            if not problems:
                break
            progress("  [AI-MASTER] global plan rejected: "
                     + "; ".join(problems[:6])
                     + (", correction retry"
                        if attempt < 2 else ""))
        if problems and _best_global is not None and all(
                p.startswith("shot_groups")
                or "neg_no_rapid_cut" in p
                or "が選んだ区間" in p
                or p.startswith("music_peak_")
                or p.startswith("scene_repeat3")
                for p in _best_global[2]):
            # fix138 completion-first (fix136 principle):
            # grouping is subordinate structure; when every
            # retry trades one grouping notation problem for
            # another, keep the least-problem AI plan and
            # execute feasible groups only (infeasible or
            # broken grouping -> singletons, logged).  The
            # creative core (kill_order/edit/neg) is the
            # AI's; no plan is fabricated.
            result = _best_global[1]
            _order = []
            for idx in result.get("kill_order") or []:
                if isinstance(idx, (int, float)) \
                        and not isinstance(idx, bool) \
                        and 0 <= int(idx) < n \
                        and int(idx) not in _order:
                    _order.append(int(idx))
            result["kill_order"] = _order
            order = _order
            _split, _actions = split_infeasible_groups(
                result, kills)
            if _actions:
                result = _split
            else:
                _g, _gp, _gd = normalize_shot_groups(
                    result.get("shot_groups"), n,
                    kill_order=_order)
                if _gp:
                    result["shot_groups"] = [
                        {"kill_positions": [i],
                         "emphasis_positions": [i],
                         "reason": "fix138 grouping "
                                   "reconcile"}
                        for i in range(n)]
                    _actions = ["broken_grouping->singletons"]
            # fix198: climax/drop outside the AI's own
            # segment is metadata misalignment (montage_46
            # attempt1: climax 260.6s vs segment 39.3-90.6s
            # killed the whole attempt).  Align into the
            # segment bounds arithmetically, like fix112
            # segment_fill; segment/order/edit stay AI's.
            _interp = result.get("music_interpretation")
            if isinstance(_interp, dict):
                _st = _finite(result.get("music_start"), 0.0)
                _en = _st + _finite(
                    result.get("music_duration"), 0.0)
                for _key in ("climax_time", "drop_time"):
                    _t = _interp.get(_key)
                    if _is_number(_t) and not (
                            _st - 0.5 <= _t <= _en + 0.5):
                        _interp[_key] = round(
                            min(max(_t, _st), _en), 3)
                        _actions.append(
                            f"{_key}区間内へ整列{_t:.1f}->"
                            f"{_interp[_key]:.1f}")
            progress(
                "  [GROUP-RECONCILE] least-problem global "
                f"candidate kept problems={_best_global[2]} "
                f"actions={_actions}")
            _soft217 = [p for p in _best_global[2]
                        if p.startswith("music_peak_")
                        or p.startswith("scene_repeat3")]
            if _soft217:
                # fix217: soft gate was named in the
                # re-question; AI kept its judgment.
                progress(
                    "  [MUSIC-PEAK] WARN accept AI "
                    "judgment after re-question: "
                    + "; ".join(_soft217))
            problems = []
        if problems:
            # fix239: mixed infeasible+scene/music sets
            # reconcile too (montage_60 attempt1).
            result, _rec_actions, problems = \
                reconcile_global_problems(
                    result, kills, problems)
            for _act239 in _rec_actions:
                progress(f"  [GROUP-RECONCILE] {_act239}")
        if problems:
            progress(
                f"  [NEG] gate_retry_count={_neg_gate_retries} "
                "gate_raise_count=1 (global)")
            _set_last_ai_master_error(
                "global plan invalid after retries: "
                + "; ".join(str(x) for x in problems[:8]))
            progress("  [AI-MASTER] global plan still invalid "
                     f"after retries{_fallback_note}")
            _unload_ollama(AI_MODEL, OLLAMA_URL)
            return None
        global_result = dict(result)
        global_result["kill_order"] = order
        progress(f"  [AI-MASTER] global ok: music "
                 f"{_finite(result.get('music_start'), 0):.1f}-"
                 f"{_finite(result.get('music_start'), 0) + _finite(result.get('music_duration'), 0):.1f}s, "
                 f"kill_order={order} ({len(order)}/{n}), "
                 f"segment_fill={segment_fill(result)}")
        progress(
            "  [AI-MASTER] kill_order_roles="
            + str([r.get("role") for r in
                   _normalized_kill_order_reasons(
                       global_result, order)]))
        # fix130 composition: stamp group/colour/finale
        # allocation into edit rows for Phase-2 prompts and
        # log the measured composition (derived = old shape,
        # diversity problems are WARN + scored per shot,
        # never a silent program regrouping).
        _ci, _cedit, _co = validate_edit_output_plan(
            global_result, n,
            max(0.0, _finite(
                (analysis or {}).get("duration"), 0.0)))
        if _cedit:
            global_result["edit_plan"] = _cedit
        _cmetrics = composition_metrics(global_result)
        _cproblems = composition_problems(global_result)
        progress(
            f"  [COMPOSITION] metrics={_cmetrics} "
            f"problems={_cproblems}")
        _soft_colours, _scp, _scd = \
            normalize_dominant_color_plan(
                global_result.get("dominant_color_plan"), n)
        if _soft_colours:
            _notes = dominant_color_soft_notes(
                _soft_colours)
            progress(
                "  [DIVERSITY-SOFT] dominant_color_plan="
                f"{_soft_colours} notes={_notes} "
                "(base consistency is AI judgment, "
                "never hard-stop)")
        progress(
            f"  [UNIT-SHOT] soft_score="
            f"{unit_shot_soft_score(global_result)} "
            f"shot_length_median_s="
            f"{_cmetrics.get('shot_length_median_s')} "
            f"kill_time_in_shot_median="
            f"{_cmetrics.get('kill_time_in_shot_median')} "
            f"kills_per_shot="
            f"{_cmetrics.get('kills_per_shot')} "
            f"colour_ratios="
            f"{_cmetrics.get('dominant_colour_ratios')} "
            f"category_ratios="
            f"{_cmetrics.get('category_ratios')}")
        # ---- Phase 2: per-shot detail ----
        # fix221: checkpoint the global plan immediately,
        # then each finished shot below.
        _checkpoint_set(key, {
            "global_result": copy.deepcopy(global_result),
            "shots": copy.deepcopy(_ckpt_shots)})
        shots = copy.deepcopy(_ckpt_shots)
        # fix237: prev_choices is rebuilt in shot order
        # inside the loop so a re-judged checkpoint shot
        # sees only the shots before it (valid or newly
        # re-judged), never itself or later shots.
        prev_choices = []
        diversity_selection = []
        _attempt_counts = []
        _adopted_at_0 = 0
        if shots:
            _reused237 = len(shots) - len(_ckpt_bad237)
            progress(
                f"  [AI-CHECKPOINT] reused_shots="
                f"{_reused237}/{n} asking "
                f"{n - _reused237} "
                f"(rejudge={sorted(i + 1 for i in _ckpt_bad237)})")
        # fix153: diversity dimensions already named in a
        # per-shot correction; CAMERA-GATE must not
        # re-question the same dimensions (double jeopardy).
        _deadline_asked_dims = set()
        _roles = [r.get("role") for r in
                  _normalized_kill_order_reasons(
                      global_result, order)]
        for i in range(n):
            if i < len(shots) and i not in _ckpt_bad237:
                prev_choices.append(
                    _prev_choice_row(shots[i]))
                continue
            shot_prompt = build_shot_prompt(
                global_result, kills, i, prev_choices,
                analysis=analysis, progress=progress)
            _energy_ctx = shot_music_context(
                analysis, global_result, i, n)
            shot_problems = []
            _correction_hint = ""
            _candidates = []
            _neg_only_candidates = []
            _reconcile_candidates = []
            # fix113: montage_11 still came out orbit_right
            # 11/13 + zoom_punch 13/13 because the retry needed
            # camera_presetとkill_effect+color ALL same and
            # color alternated; preset+effect same alone is
            # scored (same_preset_effect) ever since.
            # fix128: same range(3) attempt budget as before (no
            # extra inference), but diversity/energy is scored
            # on EVERY required-field-valid candidate, not only
            # attempt 0.  Zero violations accept immediately;
            # otherwise correction retries run and finally the
            # least-violating AI candidate is kept
            # (completion-first, Aimin).  Candidate rows are
            # deep-copied into selection records and never
            # mutated by scoring/selection.
            _attempts_used = 0
            # fix209: identical consecutive prompts banned
            # (attempt5 same 14948-char prompt x4, same fx_min
            # failure x4); corrective suffix changes each attempt.
            try:
                from .stabilize209 import PromptGuard as _PG209
                from .stabilize209 import corrective_suffix as _cs209
            except Exception as _exc:
                _except_log("prompt_guard_import", _exc,
                            once=True)
                _PG209 = _cs209 = None
            _prompt_guard209 = _PG209() if _PG209 else None
            _prev_cand209 = None
            # fix221 same-error circuit: identical structural
            # problem set twice = stop re-asking this shot
            # (best candidate / reconcile selection below,
            # else named stop).  Saves a 35-58s call that
            # montage_56 kept burning on the same answer.
            _problem_sigs221 = []
            _parse_fail224 = False

            def _append_candidate(_cand, _attempt,
                                  _deadline_problems=()):
                _score = candidate_violation_score(
                    prev_choices, _cand, total_shots=n,
                    shot_index=i, energy_context=_energy_ctx)
                _candidates.append({
                    "attempt": _attempt,
                    "row": copy.deepcopy(_cand),
                    "score": _score["score"],
                    "violation_score":
                        _score["violation_score"],
                    "ranking_score": _score["ranking_score"],
                    "novelty_bonus": _score["novelty_bonus"],
                    "raw_count": _score["raw_count"],
                    "violations": list(
                        _score["violation_names"]),
                    "declared_kill_effect":
                        _score["declared_kill_effect"],
                    "effective_kill_effects": list(
                        _score["effective_kill_effects"]),
                    # fix153: deadline-only candidates are
                    # eligible; count ranks them below
                    # deadline-clean candidates.
                    "deadline_problem_count":
                        len(_deadline_problems or ()),
                    "deadline_problems":
                        list(_deadline_problems or ()),
                })
                return _score

            # fix232: a JSON parse failure on the last
            # attempt gets one shortened re-ask instead of
            # dying (montage_58 attempt2); hard-problem
            # attempts stay capped at 3 (fix220).
            for attempt in range(4):
                if attempt == 3 and not _parse_fail224:
                    break
                # fix220: attempts capped at 3/shot.
                # montage_56 burned 5 attempts x 35-58s on
                # shot-009 (neg/diversity/structural mix)
                # then aborted the whole run anyway; a 4th/
                # 5th identical-style re-question rarely
                # converges.  Reconcile/neg-only/deadline
                # escapes below still rescue usable AI
                # candidates; diversity alone WARN-accepts.
                # fix153: attempts >=2 only for structural
                # problems.  With an eligible candidate and
                # only deadline/scored-diversity problems
                # left, best-of-2 already ran; stop.
                if attempt >= 2 and _candidates:
                    _struct_left, _dl_left = \
                        split_deadline_problems(shot_problems)
                    if not [x for x in _struct_left
                            if not str(x).startswith(
                                "diversity:")]:
                        progress(
                            f"  [DEADLINE-CAP] shot-"
                            f"{i + 1:03d} attempt={attempt} "
                            "deadline-only, best-of-2 stop "
                            f"problems={shot_problems[:4]}")
                        break
                if attempt:
                    _deadline_asked_dims |= \
                        diversity_problem_dimensions(
                            shot_problems)
                _attempts_used = attempt + 1
                ask_prompt = shot_prompt
                if _parse_fail224 and attempt:
                    # fix224/fix232: JSON parse failure ->
                    # shortened re-ask carrying the output
                    # schema (not shot_prompt[:2500], which
                    # has no field names), named problems.
                    ask_prompt = shortened_reask_prompt(
                        shot_prompt, shot_problems,
                        attempt=attempt)
                elif attempt:
                    # fix233: slim correction re-ask (schema
                    # + context + named problems/concrete
                    # values, budget 5000) instead of the
                    # whole shot prompt + suffix (montage_58
                    # shot-006: 6069 tokens, answer degraded
                    # and dropped required fields).  The
                    # fix209 "do not repeat techniques"
                    # suffix now only rides fx_min/diversity
                    # corrections it was written for; on a
                    # missing-field correction it forced
                    # needless churn of a valid choice.
                    _extra233 = (
                        (("。" + _correction_hint)
                         if _correction_hint else "")
                        + _fx_min_correction_text(
                            shot_problems,
                            global_result.get("neg_profile"))
                        + _dominant_color_correction_text(
                            shot_problems,
                            global_result.get("neg_profile"))
                        + neg_exclusion_text(
                            global_result.get("neg_profile"),
                            shot_problems)
                        + _diversity_correction_text(
                            shot_problems, prev_choices,
                            global_result.get("neg_profile"))
                        + (_cs209(
                            shot_problems,
                            prev_output=_prev_cand209,
                            eligible_ids=fx_min_eligible_ids(
                                global_result.get("neg_profile")),
                            attempt=attempt)
                           if _cs209 and any(
                               _m233 in " ".join(
                                   str(_x233) for _x233
                                   in shot_problems)
                               for _m233 in (
                                   "fx_min", "diversity",
                                   "deadline",
                                   "technique_conflict"))
                           else ""))
                    ask_prompt = correction_reask_prompt(
                        shot_prompt, shot_problems,
                        attempt=attempt, extra=_extra233)
                if _prompt_guard209 is not None:
                    _ph209, _dup209 = _prompt_guard209.check(
                        ask_prompt)
                    progress(
                        f"  [PROMPT-HASH] shot-{i + 1:03d} "
                        f"attempt={attempt} hash={_ph209} "
                        f"duplicate={_dup209}")
                    if _dup209:
                        raise RuntimeError(
                            f"shot-{i + 1:03d} identical prompt "
                            f"hash {_ph209} repeated; abort to "
                            "replan (fix209, AI-required, no "
                            "rule fallback)")
                try:
                    _t0 = time.monotonic()
                    res = _ask_ollama(
                        ask_prompt, AI_MODEL, OLLAMA_URL,
                        AI_TIMEOUT, num_predict=1000,
                        keep_alive="5m",
                        temperature=0.85 if attempt else None)
                    progress(
                        f"  [AI-PROMPT] phase=shot-{i + 1:03d} "
                        f"attempt={attempt} "
                        f"chars={prompt_stats(ask_prompt)['chars']} "
                        f"elapsed_s={time.monotonic() - _t0:.1f} "
                        + prompt_budget_note(
                            f"shot-{i + 1:03d}", ask_prompt))
                except Exception as exc:
                    shot_problems = [f"inference failed: {exc}"]
                    _parse_fail224 = True
                    if _candidates and attempt >= 1:
                        break
                    continue
                # Accept {"shots":[row]} or a bare row object.
                cand = None
                if isinstance(res, dict):
                    if isinstance(res.get("shots"), list) \
                            and res["shots"]:
                        cand = res["shots"][0]
                    elif res.get("camera_preset") or res.get("tier"):
                        cand = res
                if not isinstance(cand, dict):
                    shot_problems = ["shots[0]が無い"]
                    if _candidates and attempt >= 1:
                        break
                    continue
                _parse_fail224 = False
                # Work on a copy: validation/derivation must
                # never mutate the AI's answer object itself.
                cand = copy.deepcopy(cand)
                _prev_cand209 = copy.deepcopy(cand)
                _had_ckm = isinstance(
                    cand.get("camera_kill_moment"), dict)
                # camera_kill_moment stays required in the
                # prompt; when the AI omitted it but its own
                # camera_preset/techniques determine the
                # kill-moment move, derive it (_derived flag
                # + log below) instead of discarding the
                # whole plan.  Only when nothing can be
                # derived does the named correction retry /
                # stop apply.
                shot_problems = relabel_shot_problems(
                    missing_required_ai_fields(
                        {"shots": [cand]}, 1,
                        allow_derived_camera_kill_moment=True,
                        neg_profile=global_result.get(
                            "neg_profile")), i + 1)
                # A cancelling technique pair is named by
                # missing_required_ai_fields, but in this
                # flow it is a scored diversity violation
                # (weight 10, correction hint names it), not
                # a hard rejection: completion-first keeps
                # the least-violating candidate when every
                # attempt conflicts.  Unknown ids / >6 /
                # >2 kill-effect ids stay hard rejections.
                if shot_problems and all(
                        ":technique_conflict:" in p
                        for p in shot_problems):
                    shot_problems = []
                # fix139: numeric-only neg conflicts are
                # subordinate execution params vs the AI's
                # own declaration (fix134 principle).
                # montage_28 burned 3 attempts x 9 shots on
                # shake/flash/bloom defaults (neg retry 143);
                # zero them immediately and keep the shot.
                if shot_problems and all(
                        ":neg_conflict:" in p and p.rsplit(
                            "+", 1)[-1] in (
                            "shake", "flash_brightness",
                            "bloom_opacity")
                        for p in shot_problems):
                    cand, _nacts = reconcile_neg_conflicts(
                        cand, global_result.get(
                            "neg_profile"))
                    shot_problems = relabel_shot_problems([
                        p for p in missing_required_ai_fields(
                            {"shots": [cand]}, 1,
                            allow_derived_camera_kill_moment=True,
                            neg_profile=global_result.get(
                                "neg_profile"))
                        if ":technique_conflict:" not in p],
                        i + 1)
                    progress(
                        f"  [NEG-NUMERIC-RECONCILE] "
                        f"shot-{i + 1:03d} attempt={attempt} "
                        f"actions={_nacts}")
                # fix139 fx_min: climax/finale needs fx.
                # fix145: the [FX-MIN-KEEP] completion-first
                # bypass is removed (montage_31 shot-010 kept
                # an fx-less candidate silently).  fx_min is a
                # named correction problem on EVERY attempt;
                # when no attempt satisfies it the shot raises
                # like other AI-required fields (tradeoff: more
                # hard stops, no silent fx-less climax/finale).
                # fix147: fx_min / colour-plan problems are
                # named on EVERY attempt, even alongside other
                # problems.  Naming one problem at a time burned
                # montage_33 shot-010's 3 attempts (colour ->
                # camera_kill_moment -> fx_min) and hard-stopped
                # a run Ollama had answered fine.
                _fxp = fx_min_problem(
                    cand,
                    role=(_roles[i]
                          if i < len(_roles) else None),
                    is_finale=(i == n - 1))
                if _fxp:
                    _fx_name = f"shot-{i + 1:03d}:{_fxp}"
                    if _fx_name not in shot_problems:
                        shot_problems = list(shot_problems) + [
                            _fx_name]
                # fix149 diversity deadline: name it on the
                # shot where the assembled hard gate becomes
                # mathematically unreachable (kill_effect
                # none x7 left unique=0 with 3 shots to go,
                # then none kept being accepted to the end).
                for _dp in diversity_deadline_problems(
                        prev_choices, cand, i, n,
                        skillshot_count=_skillshot_count):
                    _dp_name = f"shot-{i + 1:03d}:{_dp}"
                    if _dp_name not in shot_problems:
                        shot_problems = list(shot_problems) + [
                            _dp_name]
                # fix145 master/per-shot colour consistency:
                # the per-shot dominant_color must follow the
                # global plan allocation (montage_31 master
                # red 10/10 vs per-shot cyan7/red2/orange1).
                _plan_colours, _pcp, _pcd = \
                    normalize_dominant_color_plan(
                        global_result.get(
                            "dominant_color_plan"), n)
                if _plan_colours and i < len(_plan_colours) \
                        and cand.get("dominant_color") \
                        != _plan_colours[i]:
                    _col_name = (
                        f"shot-{i + 1:03d}:"
                        "dominant_color_plan_mismatch:"
                        f"plan={_plan_colours[i]}"
                        f",shot={cand.get('dominant_color')}")
                    if _col_name not in shot_problems:
                        shot_problems = list(shot_problems) + [
                            _col_name]
                # fix224: (b) presentation pass/fail and
                # (c) contradictory-but-executable problems
                # WARN-accept the AI candidate at once; only
                # (a) execution-impossible problems re-ask.
                _hard224, _warn224 = \
                    classify_validation_problems(
                        shot_problems, current_shot=i + 1)
                if _warn224 and not _hard224:
                    # fix232: format-repair from the AI's
                    # own fields (capture_passes from
                    # preset+bands etc.) before accepting.
                    cand, _ract232 = \
                        reconcile_shot_candidate(
                            cand, global_result.get(
                                "neg_profile"))
                    if _ract232:
                        progress(
                            f"  [SHOT-RECONCILE] shot-"
                            f"{i + 1:03d} attempt={attempt} "
                            f"actions={_ract232} (fix232)")
                    _append_candidate(cand, attempt, _warn224)
                    progress(
                        f"  [VALIDATION-WARN-ACCEPT] shot-"
                        f"{i + 1:03d} attempt={attempt} "
                        f"problems={_warn224[:6]} "
                        "WARN: presentation judgment is the "
                        "AI's; accepted without re-question "
                        "(fix224)")
                    break
                if _warn224:
                    progress(
                        f"  [VALIDATION-WARN-ACCEPT] shot-"
                        f"{i + 1:03d} attempt={attempt} "
                        f"warn={_warn224[:6]} "
                        f"hard_reask={_hard224[:6]} (fix224)")
                    shot_problems = _hard224
                if shot_problems:
                    _structural, _deadline = \
                        split_deadline_problems(shot_problems)
                    if _deadline and not _structural:
                        # fix153: structurally valid AI
                        # candidate; only monotony/deadline
                        # problems.  Eligible immediately.
                        # fix156: accept attempt 0 at once,
                        # no deadline best-of-2 correction.
                        # montage_34: 4 such corrections cost
                        # 75.5s, all 4 answers were still
                        # deadline-violating, 2 were discarded,
                        # and the gate WARN-accepted the same
                        # monotony.  The allocation note in
                        # the attempt-0 prompt was the ask;
                        # AI judgment stands (fix151).
                        _append_candidate(
                            cand, attempt, _deadline)
                        _deadline_asked_dims |= \
                            diversity_problem_dimensions(
                                _deadline)
                        progress(
                            f"  [DEADLINE-WARN-ACCEPT] shot-"
                            f"{i + 1:03d} attempt={attempt} "
                            f"deadline={_deadline} "
                            "WARN: diversity deadline is a "
                            "re-question target only; AI "
                            "judgment accepted, never a hard "
                            "fail (fix220, Aimin rule)")
                        break
                    _neg_gate_retries += sum(
                        1 for p in shot_problems
                        if "neg_" in p)
                    if all(":neg_conflict:" in p
                           for p in shot_problems):
                        _neg_only_candidates.append(
                            (len(shot_problems), attempt,
                             copy.deepcopy(cand)))
                    # fix136: every problem-carrying
                    # candidate is a reconcile candidate;
                    # selection is least-problems first.
                    if _shot_has_presentation(cand):
                        _reconcile_candidates.append(
                            (len(shot_problems), attempt,
                             copy.deepcopy(cand),
                             list(shot_problems)))
                    # fix140: attempt2 only for major
                    # (neg/structural) problems; with a valid
                    # candidate in hand, stop at best-of-2.
                    # fix153: deadline/monotony is not
                    # major; only structural problems
                    # justify attempt 2+.
                    _major = any(
                        "neg_conflict" in p
                        or "unknown" in p
                        or "camera_kill_moment" in p
                        for p in shot_problems)
                    if attempt == 1 and _candidates \
                            and not _major:
                        progress(
                            f"  [DIVERSITY-SPEED] shot-"
                            f"{i + 1:03d} best-of-2 stop "
                            f"(non-major {shot_problems[:3]})")
                        break
                    progress(
                        f"  [AI-MASTER] shot-{i + 1:03d} "
                        f"attempt{attempt} problems="
                        f"{shot_problems[:6]} techniques="
                        f"{cand.get('techniques')!r} "
                        f"bands={cand.get('distance_band')}/"
                        f"{cand.get('camera_distance_mult')} "
                        f"{cand.get('pitch_band')}/"
                        f"{cand.get('camera_pitch_deg')}")
                    _sig221 = tuple(sorted(
                        str(x) for x in _structural))
                    if _sig221 and _sig221 in _problem_sigs221:
                        progress(
                            f"  [SAME-ERROR-CIRCUIT] "
                            f"shot-{i + 1:03d} identical "
                            f"structural problems x2 "
                            f"{list(_sig221)[:4]}; stop "
                            "re-asking (fix221)")
                        break
                    _problem_sigs221.append(_sig221)
                    continue
                if not _had_ckm and isinstance(
                        cand.get("camera_kill_moment"), dict) \
                        and cand["camera_kill_moment"].get(
                            "_derived"):
                    progress(
                        f"  [AI-MASTER] shot-{i + 1:03d} "
                        "camera_kill_moment derived "
                        "(_derived) from AI camera_preset="
                        f"{cand.get('camera_preset')}/"
                        f"techniques={cand.get('techniques')} "
                        "-> primary="
                        f"{cand['camera_kill_moment'].get('primary_technique')}")
                _combo = tuple(
                    cand.get("viewpoint_sequence") or [])
                _combo_used = sum(
                    1 for c in prev_choices
                    if tuple(c.get("viewpoint_sequence") or [])
                    == _combo)
                _same_combo = bool(_combo) and bool(
                    prev_choices) and _combo == tuple(
                        prev_choices[-1].get(
                            "viewpoint_sequence") or [])
                _score = _append_candidate(cand, attempt)
                progress(
                    f"  [DIVERSITY] shot-{i + 1:03d} "
                    f"attempt={attempt} score={_score['score']} "
                    f"violation_score="
                    f"{_score['violation_score']} "
                    f"ranking_score={_score['ranking_score']} "
                    f"novelty={_score['novelty_bonus']} "
                    f"declared={_score['declared_kill_effect']} "
                    f"effective="
                    f"{_score['effective_kill_effects']} "
                    f"raw={_score['raw_count']} "
                    f"violations={_score['violation_names']} "
                    f"same_combo={_same_combo} "
                    f"combo_used={_combo_used}"
                    + (" combo_repeated"
                       if _combo_used >= 2 else ""))
                # zero-violation candidate accepted
                # immediately (score==0 / raw_count==0);
                # novelty never delays or overrides this.
                if _score["raw_count"] == 0:
                    break
                # fix139 speed: a single minor violation
                # (score<=3, e.g. push rate clamped to the
                # janetto range) is accepted immediately;
                # best-of-3 for it cost 2 extra inferences
                # per shot (montage_28 ai_master 791s).
                if (_score["raw_count"] <= 1
                        and _score["violation_score"] <= 3):
                    progress(
                        f"  [DIVERSITY-MINOR-ACCEPT] "
                        f"shot-{i + 1:03d} attempt={attempt} "
                        f"violations="
                        f"{_score['violation_names']}")
                    break
                # fix140 speed (montage_29: best-of-3 nearly
                # every shot, ai 1031s): attempt0 score<=40
                # adopts immediately; otherwise one more
                # attempt and best-of-2 stops.  AI candidates
                # only; nothing is mutated or invented.
                if attempt == 0 and _score["score"] <= 40:
                    progress(
                        f"  [DIVERSITY-ACCEPT40] shot-"
                        f"{i + 1:03d} score={_score['score']}")
                    break
                # fix222: score>40 alone no longer buys a
                # second 35-58s call. Only severe violations
                # (weight>=8: conflict/unknown/energy/quota)
                # justify best-of-2; accumulated minor
                # monotony is WARN-accepted AI judgment.
                if attempt == 0 and not \
                        severe_diversity_violations(
                            _score["violation_names"]):
                    progress(
                        f"  [DIVERSITY-ACCEPT222] shot-"
                        f"{i + 1:03d} score={_score['score']} "
                        "no severe violation; best-of-2 "
                        "skipped, AI judgment accepted")
                    break
                if attempt == 1:
                    progress(
                        f"  [DIVERSITY-SPEED] shot-{i + 1:03d} "
                        "best-of-2 stop")
                    break
                shot_problems = [
                    "diversity: "
                    + ",".join(_score["violation_names"])]
                _correction_hint = diversity_correction_hint(
                    prev_choices, cand, _score, n, i)
            _chosen = choose_best_candidate(_candidates)
            if _chosen is None and _reconcile_candidates:
                # fix136 systemic completion-first: try
                # candidates least-problems first; accept
                # the first that reconciles to a fully
                # clean row.  Hard stop only when no
                # candidate carries usable presentation.
                _reconcile_candidates.sort(
                    key=lambda c: (c[0], c[1]))
                for _nprob, _att, _cand, _probs in \
                        _reconcile_candidates:
                    _fixed, _actions = \
                        reconcile_shot_candidate(
                            _cand,
                            global_result.get("neg_profile"))
                    _recheck = missing_required_ai_fields(
                        {"shots": [_fixed]}, 1,
                        allow_derived_camera_kill_moment=True,
                        neg_profile=global_result.get(
                            "neg_profile"))
                    _recheck = [p for p in _recheck
                                if ":technique_conflict:"
                                not in p]
                    # fix232: warn-class remainder accepts.
                    _recheck, _rw232 = \
                        classify_validation_problems(
                            relabel_shot_problems(
                                _recheck, i + 1),
                            current_shot=i + 1)
                    if _rw232:
                        progress(
                            "  [VALIDATION-WARN-ACCEPT] "
                            f"reconcile shot-{i + 1:03d} "
                            f"problems={_rw232[:6]} "
                            "(fix232)")
                    # fix145: reconcile must not resurrect an
                    # fx-less climax/finale or a colour that
                    # contradicts the global plan.
                    if fx_min_problem(
                            _fixed,
                            role=(_roles[i]
                                  if i < len(_roles) else None),
                            is_finale=(i == n - 1)):
                        continue
                    # fix153: a reconciled row whose only
                    # remaining problems are deadline/
                    # monotony is eligible (structural
                    # recheck below still hard-gates).
                    _dl_probs = diversity_deadline_problems(
                        prev_choices, _fixed, i, n,
                        skillshot_count=_skillshot_count)
                    _plan_colours, _pcp, _pcd = \
                        normalize_dominant_color_plan(
                            global_result.get(
                                "dominant_color_plan"), n)
                    if _plan_colours and i < len(_plan_colours) \
                            and _fixed.get("dominant_color") \
                            != _plan_colours[i]:
                        continue
                    if _recheck:
                        continue
                    progress(
                        f"  [SHOT-RECONCILE] shot-{i + 1:03d} "
                        f"attempt={_att} "
                        f"problems={_probs} "
                        f"actions={_actions} "
                        f"techniques="
                        f"{_fixed.get('techniques')}")
                    _score = candidate_violation_score(
                        prev_choices, _fixed, total_shots=n,
                        shot_index=i,
                        energy_context=_energy_ctx)
                    _chosen = {
                        "attempt": _att,
                        "row": _fixed,
                        "score": _score["score"],
                        "violation_score":
                            _score["violation_score"],
                        "ranking_score":
                            _score["ranking_score"],
                        "novelty_bonus":
                            _score["novelty_bonus"],
                        "raw_count": _score["raw_count"],
                        "violations":
                            list(_score["violation_names"]),
                        "declared_kill_effect":
                            _score["declared_kill_effect"],
                        "effective_kill_effects": list(
                            _score["effective_kill_effects"]),
                        "deadline_problem_count":
                            len(_dl_probs),
                        "deadline_problems": list(_dl_probs),
                    }
                    break
            if _chosen is None and _neg_only_candidates:
                # fix135: retries exhausted and every
                # candidate was valid except neg conflicts.
                # Enforce the AI's own declaration on the
                # least-conflicting candidate and re-validate;
                # accept only a fully clean row.
                _neg_only_candidates.sort(
                    key=lambda c: (c[0], c[1]))
                _fixed, _actions = reconcile_neg_conflicts(
                    _neg_only_candidates[0][2],
                    global_result.get("neg_profile"))
                _recheck = relabel_shot_problems(
                    missing_required_ai_fields(
                        {"shots": [_fixed]}, 1,
                        allow_derived_camera_kill_moment=True,
                        neg_profile=global_result.get(
                            "neg_profile")), i + 1)
                # fix148: same fx_min / colour-plan recheck as
                # the reconcile path above; without it
                # montage_32 shot-010 slipped through neg-only
                # reconcile with dominant=cyan vs plan=mono.
                if fx_min_problem(
                        _fixed,
                        role=(_roles[i]
                              if i < len(_roles) else None),
                        is_finale=(i == n - 1)):
                    _recheck = list(_recheck) + ["fx_min"]
                _recheck = list(_recheck) + \
                    diversity_deadline_problems(
                        prev_choices, _fixed, i, n,
                        skillshot_count=_skillshot_count)
                _plan_colours, _pcp, _pcd = \
                    normalize_dominant_color_plan(
                        global_result.get(
                            "dominant_color_plan"), n)
                if _plan_colours and i < len(_plan_colours) \
                        and _fixed.get("dominant_color") \
                        != _plan_colours[i]:
                    _recheck = list(_recheck) + [
                        "dominant_color_plan_mismatch"]
                # fix153/fix232: deadline/warn-only
                # recheck is eligible; hard only blocks.
                _recheck_struct, _recheck_dl = \
                    classify_validation_problems(
                        _recheck, current_shot=i + 1)
                if not _recheck_struct:
                    progress(
                        f"  [NEG-RECONCILE] shot-{i + 1:03d} "
                        f"attempt={_neg_only_candidates[0][1]} "
                        f"conflicts={_neg_only_candidates[0][0]} "
                        f"actions={_actions} "
                        f"techniques={_fixed.get('techniques')}")
                    _score = candidate_violation_score(
                        prev_choices, _fixed, total_shots=n,
                        shot_index=i,
                        energy_context=_energy_ctx)
                    _chosen = {
                        "attempt": _neg_only_candidates[0][1],
                        "row": _fixed,
                        "score": _score["score"],
                        "violation_score":
                            _score["violation_score"],
                        "ranking_score":
                            _score["ranking_score"],
                        "novelty_bonus":
                            _score["novelty_bonus"],
                        "raw_count": _score["raw_count"],
                        "violations":
                            list(_score["violation_names"]),
                        "declared_kill_effect":
                            _score["declared_kill_effect"],
                        "effective_kill_effects": list(
                            _score["effective_kill_effects"]),
                        "deadline_problem_count":
                            len(_recheck_dl),
                        "deadline_problems":
                            list(_recheck_dl),
                    }
            if _chosen is None and _reconcile_candidates:
                # fix151 multi-shot escape: a shot whose only
                # problems are diversity-deadline dimensions
                # must not hard-stop the run before the
                # assembled camera gate can re-question OTHER
                # shots.  montage_33 shot-010 attempt3 was
                # clean except kill_effect unique=1, but the
                # shot loop returned None and the gate
                # re-question (which can re-choose an earlier
                # none/radial_blur shot, plus the global-AI
                # allocation round) was never reached.  Take
                # the least-deadline-problem AI candidate
                # provisionally; the assembled hard gate
                # still decides, re-questions by name, and
                # stops if still violating.  No program
                # choice, no fallback: the candidate is the
                # AI's own, otherwise fully rechecked clean.
                _deadline_marks = (
                    "diversity_deadline",
                    "viewpoint_combo_consecutive",
                    "slow_usage_deadline",
                    "camera_preset_concentration")
                _escape = []
                for _nprob, _att, _cand, _probs in \
                        _reconcile_candidates:
                    if not _probs or not all(
                            any(m in str(x)
                                for m in _deadline_marks)
                            for x in _probs):
                        continue
                    _fixed, _actions = \
                        reconcile_shot_candidate(
                            _cand,
                            global_result.get("neg_profile"))
                    _recheck = classify_validation_problems(
                        relabel_shot_problems([
                            x for x in
                            missing_required_ai_fields(
                                {"shots": [_fixed]}, 1,
                                allow_derived_camera_kill_moment=True,
                                neg_profile=global_result.get(
                                    "neg_profile"))
                            if ":technique_conflict:"
                            not in x], i + 1),
                        current_shot=i + 1)[0]
                    if _recheck:
                        continue
                    if fx_min_problem(
                            _fixed,
                            role=(_roles[i]
                                  if i < len(_roles) else None),
                            is_finale=(i == n - 1)):
                        continue
                    _plan_colours, _pcp, _pcd = \
                        normalize_dominant_color_plan(
                            global_result.get(
                                "dominant_color_plan"), n)
                    if _plan_colours and i < len(
                            _plan_colours) and \
                            _fixed.get("dominant_color") \
                            != _plan_colours[i]:
                        continue
                    _escape.append(
                        (len(_probs), _att, _fixed, _probs))
                if _escape:
                    _escape.sort(key=lambda c: (c[0], c[1]))
                    _nprob, _att, _fixed, _probs = _escape[0]
                    progress(
                        f"  [DEADLINE-ESCAPE] shot-{i + 1:03d} "
                        f"attempt={_att} provisional AI "
                        f"candidate kept for assembled "
                        f"camera-gate re-question; deadline "
                        f"problems={_probs}")
                    _score = candidate_violation_score(
                        prev_choices, _fixed, total_shots=n,
                        shot_index=i,
                        energy_context=_energy_ctx)
                    _chosen = {
                        "attempt": _att,
                        "row": _fixed,
                        "score": _score["score"],
                        "violation_score":
                            _score["violation_score"],
                        "ranking_score":
                            _score["ranking_score"],
                        "novelty_bonus":
                            _score["novelty_bonus"],
                        "raw_count": _score["raw_count"],
                        "violations":
                            list(_score["violation_names"]),
                        "declared_kill_effect":
                            _score["declared_kill_effect"],
                        "effective_kill_effects": list(
                            _score["effective_kill_effects"]),
                    }
            if _chosen is None and any(
                    "dominant_color_plan_mismatch" in str(x)
                    for x in shot_problems):
                # fix148 plan renegotiation (DeepSeek): the shot
                # AI could not realise the global allocation
                # (montage_33 shot-010 mono vs cyan, 5 attempts).
                # Re-question the global AI once for this shot:
                # keep the allocation, or revise this position
                # to a colour the shot AI actually directed.
                # Program does not choose; a revised plan must
                # is a valid colour (fix154: diversity alone
                # never blocks), and the accepted row is an AI candidate
                # rechecked clean (fx_min + colour + required).
                _plan_colours, _pcp, _pcd = \
                    normalize_dominant_color_plan(
                        global_result.get(
                            "dominant_color_plan"), n)
                _cand_colours = sorted({
                    c[2].get("dominant_color")
                    for c in _reconcile_candidates
                    if c[2].get("dominant_color")
                    in VALID_DOMINANT_COLORS})
                if _plan_colours and _cand_colours:
                    _reneg_prompt = (
                        "# 色配分の再交渉\n"
                        f"全体計画 dominant_color_plan="
                        f"{_plan_colours}\n"
                        f"shot-{i + 1:03d} の配分は "
                        f"{_plan_colours[i]} だが、ショット演出AIは"
                        f"複数回試しても実現できず "
                        f"{_cand_colours} を演出した。\n"
                        "全体演出として判断すること: 配分を維持する"
                        "か、この位置だけショットAIの色へ変更するか。"
                        "変更色は土台一貫か山場の差し色として"
                        "判断すること。\n"
                        'JSONのみ: {"shot_dominant_color": '
                        '"gold|violet|cyan|orange|red|teal|white|'
                        'mono", "reason": "日本語1文"}')
                    try:
                        _reneg = _ask_ollama(
                            _reneg_prompt, AI_MODEL, OLLAMA_URL,
                            AI_TIMEOUT, num_predict=200,
                            keep_alive="5m", temperature=0.7)
                    except Exception as _exc:
                        _reneg = None
                        progress(
                            f"  [PLAN-RENEGOTIATE] shot-{i + 1:03d} "
                            f"inference failed: {_exc}")
                    _new_colour = (_reneg.get(
                        "shot_dominant_color")
                        if isinstance(_reneg, dict) else None)
                    progress(
                        f"  [PLAN-RENEGOTIATE] shot-{i + 1:03d} "
                        f"plan={_plan_colours[i]} "
                        f"candidates={_cand_colours} "
                        f"ai_answer={_new_colour}")
                    if _new_colour in VALID_DOMINANT_COLORS \
                            and _new_colour != _plan_colours[i]:
                        _new_plan = list(_plan_colours)
                        _new_plan[i] = _new_colour
                        if True:  # fix154 soft colour
                            global_result[
                                "dominant_color_plan"] = _new_plan
                            progress(
                                f"  [PLAN-RENEGOTIATE] "
                                f"shot-{i + 1:03d} plan "
                                f"{_plan_colours[i]}->"
                                f"{_new_colour} (AI decision) "
                                f"plan={_new_plan}")
                            for _nprob, _att, _cand, _probs in \
                                    sorted(
                                        _reconcile_candidates,
                                        key=lambda c: (c[0], c[1])):
                                if _cand.get(
                                        "dominant_color") \
                                        != _new_colour:
                                    continue
                                _fixed, _actions = \
                                    reconcile_shot_candidate(
                                        _cand,
                                        global_result.get(
                                            "neg_profile"))
                                _recheck = \
                                    classify_validation_problems(
                                        relabel_shot_problems([
                                            x for x in
                                            missing_required_ai_fields(
                                                {"shots": [_fixed]}, 1,
                                                allow_derived_camera_kill_moment=True,
                                                neg_profile=global_result.get(
                                                    "neg_profile"))
                                            if ":technique_conflict:"
                                            not in x], i + 1),
                                        current_shot=i + 1)[0]
                                # fix153: deadline-only
                                # remainder is eligible.
                                if _recheck or fx_min_problem(
                                        _fixed,
                                        role=(_roles[i]
                                              if i < len(_roles)
                                              else None),
                                        is_finale=(i == n - 1)):
                                    continue
                                _score = candidate_violation_score(
                                    prev_choices, _fixed,
                                    total_shots=n, shot_index=i,
                                    energy_context=_energy_ctx)
                                _chosen = {
                                    "attempt": _att,
                                    "row": _fixed,
                                    "score": _score["score"],
                                    "violation_score":
                                        _score["violation_score"],
                                    "ranking_score":
                                        _score["ranking_score"],
                                    "novelty_bonus":
                                        _score["novelty_bonus"],
                                    "raw_count":
                                        _score["raw_count"],
                                    "violations": list(
                                        _score["violation_names"]),
                                    "declared_kill_effect":
                                        _score[
                                            "declared_kill_effect"],
                                    "effective_kill_effects": list(
                                        _score[
                                            "effective_kill_effects"]),
                                }
                                break
            if _chosen is None:
                progress(
                    f"  [NEG] gate_retry_count="
                    f"{_neg_gate_retries} gate_raise_count=1 "
                    f"(shot-{i + 1:03d})")
                _set_last_ai_master_error(
                    f"shot-{i + 1:03d} invalid after "
                    f"{_attempts_used} attempts: "
                    + ", ".join(shot_problems[:10]))
                progress(f"  [AI-MASTER] shot-{i + 1:03d} detail "
                         "invalid after retry: "
                         + ", ".join(shot_problems[:10])
                         + _fallback_note)
                _unload_ollama(AI_MODEL, OLLAMA_URL)
                return None
            _attempt_counts.append(_attempts_used)
            if _chosen["attempt"] == 0:
                _adopted_at_0 += 1
            row = copy.deepcopy(_chosen["row"])
            _mode = ("zero" if _chosen["raw_count"] == 0
                     else "best-of-N")
            diversity_selection.append({
                "shot_id": f"shot-{i + 1:03d}",
                "shot_index": i,
                "candidates": len(_candidates),
                "chosen_attempt": _chosen["attempt"],
                "score": _chosen["score"],
                "violation_score":
                    _chosen.get("violation_score"),
                "ranking_score": _chosen.get("ranking_score"),
                "novelty_bonus": _chosen.get("novelty_bonus"),
                "raw_count": _chosen["raw_count"],
                "mode": _mode,
                "violations": list(_chosen["violations"]),
                "declared_kill_effect":
                    _chosen.get("declared_kill_effect"),
                "effective_kill_effects": list(
                    _chosen.get("effective_kill_effects")
                    or []),
                "deadline_problem_count":
                    _chosen.get("deadline_problem_count", 0),
            })
            progress(
                f"  [DIVERSITY-SELECT] shot-{i + 1:03d} "
                f"candidates={len(_candidates)} "
                f"chosen_attempt={_chosen['attempt']} "
                f"score={_chosen['score']} "
                f"raw={_chosen['raw_count']} mode={_mode} "
                f"violations={_chosen['violations']}")
            if i < len(shots):
                # fix237: replace the re-judged checkpoint
                # shot in place; later valid shots stand.
                shots[i] = row
            else:
                shots.append(row)
            # fix221: persist finished shots immediately;
            # an abort after this line reuses them.
            _checkpoint_set(key, {
                "global_result": copy.deepcopy(global_result),
                "shots": copy.deepcopy(shots)})
            prev_choices.append(
                _prev_choice_row(row))
            progress(f"  [AI-MASTER] shot-{i + 1:03d}/{n} "
                     f"preset={row.get('camera_preset')} "
                     f"effect={row.get('kill_effect')} "
                     f"color={row.get('skillshot_color')} "
                     f"fast={row.get('speed_ramp_fast')} "
                     f"slow={row.get('speed_ramp_slow')}")
        # fix146 camera-diversity hard gate: soft scoring let
        # montage_32 ship viewpoint combos=2 / kill_effect=1 /
        # colour=1.  Violation = named re-question to the AI
        # for the offending shots only (program chooses
        # nothing); still violating after re-asks = stop, no
        # rule fallback.
        # fix153: at most one re-question round (one
        # attempt per offending shot, concrete unused
        # dictionary, severity-improving answers only,
        # dominant allocation + fx_min rechecked), skipped
        # when the same dimensions were already named in
        # per-shot corrections; still violating = WARN
        # accept AI judgment (fix151), never a hard stop
        # for monotony alone.
        _gate_problems, _gate_offending = \
            camera_diversity_hard_gate(
            shots, skillshot_count=_skillshot_count)
        if _gate_problems:
            progress(
                "  [CAMERA-GATE] hard gate violations="
                f"{_gate_problems} offending="
                f"{[i + 1 for i in _gate_offending]} "
                "named re-question to AI")
            # fix153: one gate round max, skipped entirely
            # when the same dimensions were already
            # re-questioned in the per-shot loop.  The
            # fix149 global-allocation escape round is
            # removed: montage_33 spent 6 calls/133s there
            # and still WARN-accepted AI monotony.
            _gate_rounds, _gate_dims = \
                camera_gate_requestion_plan(
                    _gate_problems, _deadline_asked_dims)
            if _gate_rounds == 0:
                progress(
                    "  [CAMERA-GATE] skip re-question: "
                    f"dimensions {sorted(_gate_dims)} "
                    "already named in per-shot corrections "
                    f"(asked={sorted(_deadline_asked_dims)}); "
                    "WARN-accept AI judgment (fix153)")
            for _gate_round in range(_gate_rounds):
                if not _gate_problems:
                    break
                for _gi in list(_gate_offending[:3]):  # fix222 cap 8->3
                    _feedback = ""
                    # fix153: one attempt per shot.
                    for _gatt in range(1):
                        _gate_problems, _gate_offending = \
                            camera_diversity_hard_gate(
            shots, skillshot_count=_skillshot_count)
                        if not _gate_problems:
                            break
                        _others = [prev_choices[j]
                                   for j in range(len(shots))
                                   if j != _gi]
                        _gprompt = build_shot_prompt(
                            global_result, kills, _gi, _others,
                            analysis=analysis,
                            progress=progress)
                        # fix233: same slim correction
                        # re-ask as the per-shot path (the
                        # gate re-ask also resent the whole
                        # shot prompt over budget).
                        _gprompt = correction_reask_prompt(
                            _gprompt, _gate_problems,
                            attempt=_gatt + 1,
                            extra=(
                                _diversity_correction_text(
                                    _gate_problems,
                                    [shots[j] for j in
                                     range(len(shots))
                                     if j != _gi],
                                    global_result.get(
                                        "neg_profile"))
                                + "回り込み・離れて寄る・緩急・"
                                "スロー(spd_slow_kill)も"
                                "選択肢です。neg_no_shakeは"
                                "シェイクだけ禁止で、スローは"
                                "許可されています。"
                                + (f"前回の再質問回答の問題: "
                                   f"{_feedback}。必ず直すこと。"
                                   if _feedback else "")),
                            instruction=(
                                "全体計画が多様性条件を満たして"
                                "いません。使用回数表は他"
                                "ショット全体の実測です。"
                                "多様性不足の次元だけ変え、"
                                "このショットを再演出する"
                                "こと。"))
                        try:
                            # fix153: gate calls were
                            # invisible in timing logs.
                            _gt0 = time.monotonic()
                            _gres = _ask_ollama(
                                _gprompt, AI_MODEL, OLLAMA_URL,
                                AI_TIMEOUT, num_predict=600,
                                keep_alive="5m",
                                temperature=0.85)
                            progress(
                                f"  [AI-PROMPT] phase="
                                f"camera-gate-shot-{_gi + 1:03d} "
                                f"attempt={_gatt} "
                                f"chars={prompt_stats(_gprompt)['chars']} "
                                f"elapsed_s="
                                f"{time.monotonic() - _gt0:.1f} "
                                + prompt_budget_note(
                                    f"camera-gate-shot-"
                                    f"{_gi + 1:03d}", _gprompt))
                        except Exception as _gexc:
                            progress(
                                "  [CAMERA-GATE] re-question "
                                f"failed shot-{_gi + 1:03d}: "
                                f"{_gexc}")
                            _feedback = f"inference failed: {_gexc}"
                            continue
                        _gcand = None
                        if isinstance(_gres, dict):
                            if isinstance(
                                    _gres.get("shots"), list) \
                                    and _gres["shots"]:
                                _gcand = _gres["shots"][0]
                            elif _gres.get("camera_preset") \
                                    or _gres.get("tier"):
                                _gcand = _gres
                        if not isinstance(_gcand, dict):
                            _feedback = "shots[0]が無い"
                            continue
                        _gcand = copy.deepcopy(_gcand)
                        _gprobs = relabel_shot_problems([
                            p for p in
                            missing_required_ai_fields(
                                {"shots": [_gcand]}, 1,
                                allow_derived_camera_kill_moment=True,
                                neg_profile=global_result.get(
                                    "neg_profile"))
                            if ":technique_conflict:" not in p],
                            _gi + 1)
                        # dominant allocation + fx_min recheck
                        # (fix146 re-question skipped both, so
                        # a re-chosen shot could break the
                        # colour plan / fx_min silently).
                        _plan_colours, _pcp, _pcd = \
                            normalize_dominant_color_plan(
                                global_result.get(
                                    "dominant_color_plan"), n)
                        if _plan_colours and _gi < len(
                                _plan_colours) and \
                                _gcand.get("dominant_color") \
                                != _plan_colours[_gi]:
                            _gprobs.append(
                                "dominant_color_plan_mismatch:"
                                f"plan={_plan_colours[_gi]},"
                                f"shot={_gcand.get('dominant_color')}")
                        if fx_min_problem(
                                _gcand,
                                role=(_roles[_gi]
                                      if _gi < len(_roles)
                                      else None),
                                is_finale=(_gi == n - 1)):
                            _gprobs.append(
                                "fx_min:climax_finale_needs_fx")
                        # fix232: warn-class problems do not
                        # invalidate a gate re-choice.
                        _gprobs, _gw232 = \
                            classify_validation_problems(
                                _gprobs,
                                current_shot=_gi + 1)
                        if _gw232:
                            progress(
                                "  [VALIDATION-WARN-ACCEPT] "
                                f"camera-gate shot-{_gi + 1:03d} "
                                f"problems={_gw232[:6]} "
                                "(fix232)")
                        if _gprobs:
                            progress(
                                "  [CAMERA-GATE] re-question "
                                "answer invalid "
                                f"shot-{_gi + 1:03d} "
                                f"attempt={_gatt}: "
                                f"{_gprobs[:4]}")
                            _feedback = ", ".join(
                                str(x) for x in _gprobs[:6])
                            _feedback += \
                                _dominant_color_correction_text(
                                    _gprobs,
                                    global_result.get(
                                        "neg_profile"))
                            _feedback += _fx_min_correction_text(
                                _gprobs,
                                global_result.get(
                                    "neg_profile"))
                            continue
                        _before = camera_gate_severity(
                            shots,
                            skillshot_count=_skillshot_count)
                        _sim = list(shots)
                        _sim[_gi] = _gcand
                        _after = camera_gate_severity(
                            _sim,
                            skillshot_count=_skillshot_count)
                        if _after >= _before:
                            progress(
                                "  [CAMERA-GATE] re-question "
                                "answer does not improve gate "
                                f"shot-{_gi + 1:03d} "
                                f"attempt={_gatt}: severity "
                                f"{_before}->{_after} effect="
                                f"{_gcand.get('kill_effect')} "
                                f"view={_gcand.get('viewpoint_sequence')} "
                                f"color={_gcand.get('skillshot_color')}")
                            _feedback = (
                                "多様性が改善していない"
                                f"(severity {_before}->{_after})。"
                                "上の未使用辞書から必ず別の値を"
                                "選ぶこと")
                            continue
                        shots[_gi] = _gcand
                        prev_choices[_gi] = \
                            _prev_choice_row(_gcand)
                        progress(
                            "  [CAMERA-GATE] shot-"
                            f"{_gi + 1:03d} re-chosen by AI: "
                            f"view={_gcand.get('viewpoint_sequence')} "
                            f"effect={_gcand.get('kill_effect')} "
                            f"color={_gcand.get('skillshot_color')} "
                            f"severity {_before}->{_after}")
                        break
                    _gate_problems, _gate_offending = \
                        camera_diversity_hard_gate(
            shots, skillshot_count=_skillshot_count)
                    if not _gate_problems:
                        break
            if _gate_problems:
                # fix151 (Aimin): "AIに全て判断されていいよ
                # そのへん ただ、今ある技術書をたくさん
                # つかってくれればいいなってかんじ" +
                # "加速とかもそうだよ".  Monotony alone must
                # not stop completion when it is the AI's
                # judgment after named re-question rounds
                # (multi-shot, then global allocation).
                # Address his complaint by presentation /
                # pacing (allocation note, catalog-use note,
                # featured rotation), log the shortfall, and
                # complete with the AI's own plan.  This is
                # not a rule fallback: every value remains
                # AI-chosen.
                progress(
                    "  [CAMERA-GATE] WARN still violating "
                    f"after re-question: {_gate_problems}; "
                    "accepting AI judgment (monotony alone "
                    "does not stop completion, fix151)")
            else:
                progress("  [CAMERA-GATE] hard gate satisfied "
                         "after AI re-question")
        # fix153 soft colour-scatter log (never a stop).
        progress(
            "  [COLOR_BASE] "
            f"{color_base_metrics(shots, global_result.get('base_grade'), global_result.get('dominant_color_plan'))} "
            "soft_only=true (AI judgment final)")
        _unload_ollama(AI_MODEL, OLLAMA_URL)
        # fix221: gate re-choices are finished AI answers
        # too; checkpoint them before assembly.
        _checkpoint_set(key, {
            "global_result": copy.deepcopy(global_result),
            "shots": copy.deepcopy(shots)})
        result = dict(global_result)
        result["neg_gate_retry_count"] = _neg_gate_retries
        result["neg_gate_raise_count"] = 0
        result["shots"] = shots
        result["diversity_selection"] = diversity_selection
        if _orig_indices is not None:
            # remap subset indices back to original kill indices;
            # kill_order_reasons kill_index follows the same map.
            result["kill_order"] = [_orig_indices[i]
                                    for i in result["kill_order"]]
            for _r in result.get("kill_order_reasons") or []:
                if isinstance(_r, dict) and isinstance(
                        _r.get("kill_index"), (int, float)) \
                        and not isinstance(_r.get("kill_index"), bool) \
                        and 0 <= int(_r["kill_index"]) < len(_orig_indices):
                    _r["kill_index"] = _orig_indices[int(_r["kill_index"])]
            result["preselected_kills"] = list(_orig_indices)
        plan = validate_master_plan(result, analysis, _all_kills, cfg)
        _expect = (sorted(_orig_indices) if _orig_indices is not None
                   else list(range(n)))
        if not plan or sorted(plan["kill_order"]) != _expect:
            _set_last_ai_master_error(
                "assembled plan invalid (validate_master_plan)")
            progress("  [AI-MASTER] assembled plan invalid"
                     f"{_fallback_note}")
            return None
        missing = missing_required_ai_fields(
            result, n,
            allow_derived_camera_kill_moment=True) \
            + missing_master_fields(result, n)
        # camera_preset_repeat3 across the assembled plan: the
        # per-shot prompts already forbid it; if it still happens
        # it is logged, not silently rewritten by the program.
        repeat3 = [m for m in missing
                   if "camera_preset_repeat3" in m]
        # technique_conflict was already scored per-shot and
        # is WARN-logged in the diversity shortfall below;
        # completion-first keeps the least-violating plan.
        _conflicts = [m for m in missing
                      if ":technique_conflict:" in m]
        # fix137: segment alignment (program arithmetic) can
        # shrink a shot group below the neg_no_rapid_cut 8s
        # floor after the global gate passed (7.5s measured);
        # that structural contradiction must not discard a
        # complete AI plan at assembly.  WARN-log it instead.
        _rapid = [m for m in missing
                  if "neg_no_rapid_cut" in m]
        if _rapid:
            progress("  [AI-MASTER] WARN rapid_cut after "
                     f"alignment: {_rapid}")
        missing = [m for m in missing
                   if "camera_preset_repeat3" not in m
                   and ":technique_conflict:" not in m
                   and "neg_no_rapid_cut" not in m]
        # fix224: assembled (b)/(c) problems WARN-accept;
        # only execution-impossible fields stop the run.
        missing, _warn224 = classify_validation_problems(
            missing)
        if _warn224:
            progress(
                "  [VALIDATION-WARN-ACCEPT] assembled "
                f"problems={_warn224[:8]} WARN: AI "
                "judgment accepted (fix224)")
        if repeat3:
            progress("  [AI-MASTER] WARN preset 3連続: "
                     + ", ".join(repeat3))
        _div = diversity_problems(shots) \
            + system_diversity_problems(shots)
        if _div:
            # fix116 measured: hard-failing here discarded a
            # complete 13-shot plan (692s) for band repeat3
            # after per-shot retries already ran.  Diversity
            # is enforced per-shot with named retries; the
            # assembled check logs the shortfall instead of
            # destroying completion (program never swaps
            # AI choices itself).
            progress("  [AI-MASTER] WARN diversity shortfall: "
                     + ", ".join(_div))
        for _soft in diversity_soft_notes(shots):
            progress(f"  {_soft}")
        progress(
            f"  [CATALOG_DIVERSITY] "
            f"{catalog_diversity_metrics(shots)}")
        if _attempt_counts:
            progress("  [DIVERSITY-SPEED] avg_attempts="
                     f"{sum(_attempt_counts)/len(_attempt_counts):.2f} "
                     f"adopted_at_0={_adopted_at_0}/{len(_attempt_counts)} "
                     f"attempts={_attempt_counts}")
        _prims=[((s.get("camera_kill_moment") or {}).get("primary_technique")) for s in shots]
        _prims=[p for p in _prims if p]
        if _prims:
            from collections import Counter as _Counter
            _dist=dict(_Counter(_prims))
            progress(f"  [CAMERA-DISTRIBUTION] {_dist} unique={len(_dist)}")
            if len(_prims)>=4 and (max(_dist.values())>len(_prims)/2 or len(_dist)<3):
                progress("  [CAMERA-GATE] WARN monotony (AI choice kept)")
        progress(f"  [NEG] metrics={neg_metrics(result)} "
                 f"gate_retry_count={_neg_gate_retries} "
                 "gate_raise_count=0")
        _metrics = diversity_metrics(shots)
        progress(
            f"  [DIVERSITY] assembled metrics={_metrics} "
            "foundation_consecutive="
            f"{_metrics['foundation_system_consecutive']} "
            "appearance_consecutive="
            f"{_metrics['appearance_system_consecutive']} "
            "selection=" + str([
                (s["shot_id"], s["chosen_attempt"], s["score"],
                 s["mode"]) for s in diversity_selection]))
        if missing:
            _set_last_ai_master_error(
                "assembled plan missing: "
                + ", ".join(str(x) for x in missing[:8]))
            progress("  [AI-MASTER] assembled plan missing: "
                     + ", ".join(missing[:12]) + _fallback_note)
            return None
        if not _conflicts and _orig_indices is None:
            # a conflict-carrying best-of-N plan completes
            # this run but is not cached for reuse
            _cache_set(key, result)
        progress(
            f"  [AI-MASTER] music {plan['music_start']:.1f}-"
            f"{plan['music_start'] + plan['music_duration']:.1f}s, "
            f"kills order={plan['kill_order']} "
            f"({len(plan['kill_order'])}/{n}), mood={plan['mood']}, "
            f"segment_fill={segment_fill(result)}")
        if plan["reason"]:
            progress(f"  [AI-MASTER] {plan['reason']}")
        progress(music_peak_log_line(
            plan.get("music_peak_verification"),
            plan.get("music_segment_shifts"),
            attempt="final"))
        interp = plan.get("music_interpretation") or {}
        if interp:
            progress(
                "  [AI-EDIT] 音楽解釈: "
                f"climax={interp.get('climax_time')}s "
                f"drop={interp.get('drop_time')}s "
                f"{interp.get('structure') or ''}")
        if plan.get("edit_plan"):
            progress(
                "  [AI-EDIT] 音ハメ編集計画: " + ", ".join(
                    f"{e.get('shot_duration_seconds', '-')}s/"
                    f"cut:{e.get('cut_on', '-')}/"
                    f"kill:{e.get('kill_on', '-')}"
                    for e in plan["edit_plan"]))
        if plan.get("output_plan"):
            progress(f"  [AI-EDIT] 出力構成: {plan['output_plan']}")
        _combos_all = ["->".join(r.get("viewpoint_sequence")
                                 or []) for r in shots]
        progress(f"  [DIVERSITY] viewpoint_combos={_combos_all} "
                 f"unique_combos={len(set(_combos_all))} "
                 f"unique_presets="
                 f"{len({r.get('camera_preset') for r in shots})}")
        for _i, _r in enumerate(shots):
            _c = shot_music_context(
                analysis, global_result, _i, n)
            progress(
                f"  [ENERGY-ARC] shot-{_i + 1:03d} "
                f"rel={_c['rel_position']} "
                f"section={_c['section']} "
                f"section_key={_c['section_key']} "
                f"energy={_c['energy']} "
                f"energy_at={_c['energy_at']} "
                f"energy_trend={_c['energy_trend']} "
                f"climax_distance_beats="
                f"{_c['climax_distance_beats']} "
                f"tier={_r.get('tier')} "
                f"dist={_r.get('camera_distance_mult')} "
                f"pitch={_r.get('camera_pitch_deg')} "
                f"effect={_r.get('kill_effect')} "
                f"emph={_r.get('skillshot_emphasis')} "
                f"beat={_r.get('beat_effect')}")
        # fix125: corr logs share pearson_corr/_shot_intensity
        # with the energy gate; metrics log shares
        # diversity_metrics with the system gates.
        _ctxs = [shot_music_context(analysis, global_result,
                                    _i, n)
                 for _i in range(len(shots))]
        _eprobs = energy_alignment_problems(shots, _ctxs)
        if _eprobs:
            progress("  [ENERGY-ARC] WARN alignment: "
                     + ", ".join(_eprobs))
        progress(f"  [DIVERSITY] metrics="
                 f"{diversity_metrics(shots)}")
        for _label, _vals in (
                ("intensity", [_shot_intensity(r) for r in shots]),
                ("emphasis", [_finite(
                    r.get("skillshot_emphasis"), 0.0)
                    for r in shots]),
                ("tier", [{"quiet": 0, "medium": 1,
                           "hot": 2}.get(r.get("tier"), 1)
                          for r in shots]),
                ("speed_fast", [_finite(
                    r.get("speed_ramp_fast"), 1.0)
                    for r in shots])):
            _corr = pearson_corr(
                [(c["energy_at"], v)
                 for c, v in zip(_ctxs, _vals)])
            if _corr is not None:
                progress(f"  [ENERGY-ARC] corr(energy,{_label})="
                         f"{_corr}")
        effects = sorted({str(r.get("kill_effect"))
                          for r in shots})
        _eff_effects = sorted({
            eff for r in shots
            for eff in _row_effective_kill_effects(r)})
        colors = sorted({str(r.get("skillshot_color"))
                         for r in shots})
        fasts = [_finite(r.get("speed_ramp_fast"), 1.0)
                 for r in shots]
        progress(f"  [AI-MASTER] diversity "
                 f"declared_kill_effect={effects} "
                 f"effective_kill_effect={_eff_effects} "
                 f"color={colors} speed_fast_range="
                 f"{min(fasts):.2f}-{max(fasts):.2f}")
        return plan
    except Exception as exc:
        _set_last_ai_master_error(
            f"{type(exc).__name__}: {exc}")
        progress(f"  [AI-MASTER] FAILED "
                 f"({type(exc).__name__}: {exc}){_fallback_note}")
        _unload_ollama(AI_MODEL, OLLAMA_URL)
        return None


def apply_master_shots(shot_plan, master):
    """Apply the master plan's per-shot direction to a shot plan."""
    if not isinstance(shot_plan, dict) \
            or not isinstance(master, dict):
        return shot_plan
    rows = []
    for i, row in enumerate(master.get("shots") or []):
        row = dict(row) if isinstance(row, dict) else {}
        row.setdefault("shot_id", f"shot-{i + 1:03d}")
        rows.append(row)
    _validate_and_apply(shot_plan, {
        "mood": master.get("mood"), "shots": rows})
    _edit_rows = master.get("edit_plan") or []
    for _si, shot in enumerate(shot_plan.get("shots") or []):
        if not isinstance(shot, dict):
            continue
        # fix130 grouped shot: fewer plan shots than kills.
        # The merged shot carries its member kill positions;
        # its transition/source come from the first member,
        # its direction row from the emphasis representative
        # (shot_id, applied above by _validate_and_apply).
        _positions = shot.get("group_kill_positions")
        if not (isinstance(_positions, list) and _positions
                and all(isinstance(p, int)
                        and 0 <= p < len(_edit_rows)
                        for p in _positions)):
            _positions = [_si] if _si < len(_edit_rows) else []
        erow = (_edit_rows[_positions[0]]
                if _positions else None)
        if isinstance(erow, dict):
            shot.setdefault("ai_edit", erow)
            if erow.get("dominant_color") and not shot.get(
                    "ai_dominant_color"):
                shot["ai_dominant_color"] = \
                    erow["dominant_color"]
            if shot.get("is_finale") and master.get(
                    "finale_style"):
                shot["ai_finale_style"] = \
                    master["finale_style"]
            # fix130: a named tr_* technique executes first
            # (documented precedence); edit_plan transition
            # must not silently overwrite it.
            _tech_fields = shot.get("ai_technique_fields") or []
            if erow.get("transition_seconds") is not None \
                    and "ai_transition_seconds" \
                    not in _tech_fields \
                    and not shot.get(
                        "group_internal_boundary"):
                shot["ai_transition_seconds"] = erow[
                    "transition_seconds"]
            if erow.get("transition_in") \
                    and "ai_transition" not in _tech_fields:
                shot["ai_transition"] = erow["transition_in"]
            if erow.get("source"):
                shot["ai_source"] = erow["source"]
    shot_plan["ai_master"] = {
        "music_start": master.get("music_start"),
        "music_duration": master.get("music_duration"),
        "kill_order": master.get("kill_order"),
        "kill_order_reasons": master.get("kill_order_reasons"),
        "reason": master.get("reason"),
        "music_interpretation": master.get("music_interpretation"),
        "music_peak_verification": master.get(
            "music_peak_verification"),
        "music_segment_shifts": master.get(
            "music_segment_shifts"),
        "music_analysis_summary": master.get(
            "music_analysis_summary"),
        "edit_plan": master.get("edit_plan"),
        "output_plan": _merge_audio_techniques_into_output_plan(
            master.get("output_plan"), rows),
        "total_pass_budget": master.get("total_pass_budget"),
        # fix128 additive; None on pre-fix128 cached plans.
        "diversity_selection": master.get(
            "diversity_selection"),
        # fix130 composition layer record.
        "shot_groups": master.get("shot_groups"),
        "shot_groups_derived": master.get(
            "shot_groups_derived"),
        "dominant_color_plan": master.get(
            "dominant_color_plan"),
        "base_grade": master.get("base_grade"),
        "color_base": master.get("color_base"),
        "finale_style": master.get("finale_style"),
        "finale_style_derived": master.get(
            "finale_style_derived"),
        "composition_metrics": master.get(
            "composition_metrics"),
        "composition_problems": master.get(
            "composition_problems"),
        "unit_shot_soft": master.get("unit_shot_soft"),
        # fix131 neg declaration + verification metrics
        "neg_profile": master.get("neg_profile"),
        "neg_metrics": master.get("neg_metrics"),
        "neg_gate_retry_count": master.get(
            "neg_gate_retry_count"),
        "neg_gate_raise_count": master.get(
            "neg_gate_raise_count"),
        "model": master.get("model") or AI_MODEL,
    }
    if master.get("output_plan"):
        shot_plan["ai_output_plan"] = \
            _merge_audio_techniques_into_output_plan(
                master["output_plan"], rows)
    return shot_plan


def status():
    if not AI_DIRECTOR_ENABLED:
        return {"available": False, "reason": "disabled"}
    try:
        if not OLLAMA_URL.lower().startswith(
                ("http://", "https://")):
            raise ValueError(f"invalid Ollama URL: {OLLAMA_URL!r}")
        req = urllib.request.Request(f"{OLLAMA_URL}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read(1_000_001))
        raw_models = (tags.get("models")
                      if isinstance(tags, dict) else None)
        models = [m["name"] for m in
                  (raw_models if isinstance(raw_models, list)
                   else [])
                  if isinstance(m, dict)
                  and isinstance(m.get("name"), str)]
        base = AI_MODEL.split(":")[0]
        has_model = any(m == AI_MODEL
                        or m.startswith(base + ":")
                        for m in models)
        return {"available": has_model, "url": OLLAMA_URL,
                "model": AI_MODEL, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}
