"""Single source for shared montage constants (cleanup B).

Only values that were already identical across modules are
unified here.  Where execution paths genuinely disagree
(bloom apply 0.25 vs render 0.40, saturation apply 1.80 vs
base/render 1.35, flash apply 0.25 vs render 0.20) the
constants are named per path and keep their current values:
picking one winner is a presentation decision, not cleanup.
video_critic.py is owned by another team and still carries
its own copies (CAP_SHAKE=1.50 unused, boost caps); see the
cleanup report for the split-value inventory.
"""

# Camera pitch: AI field, presets, solver and filming all
# clamp to the same 25-65deg execution range (fix115).
PITCH_MIN_DEG = 25.0
PITCH_MAX_DEG = 65.0
DISTANCE_MULT_RANGE = (0.75, 1.35)

# Cinema bar: 65px at 1080p is the default; the AI fraction
# itself may go smaller (0..0.15).
# Exact fraction (not rounded): render filter strings
# and _cinema_bar222 historically used 65.0/1080.0 itself.
CINEMA_BAR_DEFAULT = 65.0 / 1080.0
CINEMA_BAR_MAX = 0.15

# Effect caps.  *_CAP = director apply clamp;
# *_RENDER_CAP = render-side safety clamp (different value,
# kept as-is pending a decision).
BLOOM_CAP = 0.25
BLOOM_RENDER_CAP = 0.40
FLASH_CAP = 0.25
FLASH_RENDER_CAP = 0.20
KILL_FLASH_DEFAULT = 0.18
SHAKE_CAP = 1.5

# Colour ranges: contrast agrees everywhere (0.90-1.30);
# saturation apply (1.80) vs base_grade/render (1.35) split.
SATURATION_APPLY_RANGE = (0.80, 1.80)
SATURATION_BASE_RANGE = (0.80, 1.35)
CONTRAST_RANGE = (0.90, 1.30)

SPEED_SLOW_RANGE = (0.50, 0.85)
SPEED_FAST_RANGE = (1.00, 1.40)

BGM_VOLUME_RANGE = (0.25, 0.90)
GAME_VOLUME_RANGE = (0.20, 1.0)

# Push-in profile execution bounds (director + render).
PUSH_RATE_RANGE = (20.0, 35.0)      # %/s, janetto measured
PUSH_DURATION_RANGE = (1.0, 2.5)    # s
PUSH_DEFAULT_DURATION_S = 1.8
PUSH_DERIVED_RATE = 25.0

# Shot duration floor agreed by director/one_click; the
# caps split (director 7.5/15 vs one_click 6.5/12.5 fix226,
# proportional shrink floor 2.8) and stay at their sites.
SHOT_DURATION_MIN_S = 3.2

XFADE_DURATION = 0.15

# Transition vocabulary: director list includes "cut";
# the xfade execution list is exactly the rest, same order.
VALID_TRANSITIONS = ("cut", "fade", "fadeblack", "fadewhite",
                     "wipeleft", "wiperight", "wipeup",
                     "wipedown", "slideleft", "slideright",
                     "dissolve", "zoomin", "pixelize",
                     "circleopen", "radial", "hblur")
XFADE_TRANSITIONS = VALID_TRANSITIONS[1:]
VALID_TRANSITION_MASKS = (
    "none", "flash_mask", "dark_mask", "blur_mask",
    "zoom_mask", "whip_mask", "glitch_mask",
    "motion_blur_mask")
