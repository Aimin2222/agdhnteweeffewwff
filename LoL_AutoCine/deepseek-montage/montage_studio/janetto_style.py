"""Janetto / lolnam-style aesthetic reference for the VLM critic.

The critic only sees rendered frames.  Its job is to keep the shots that
already read like a montage and to strengthen the ones that still look like
raw gameplay.  Everything here follows Aimin's rejected-effects list: no
kill/SKILLSHOT text, no film grain, no dark vignette, no constant chromatic
aberration, no ``between()`` step flashing and no excessive shake.
"""
from __future__ import annotations

JANETTO_CRITERIA = """\
## Janetto / lolnam-style montage criteria

Score each axis from 1 (raw gameplay) to 5 (finished montage).

1. VIVIDNESS (1-5)
   - 5: Skill / skin VFX glow reads clearly. The kill has a smooth
        highlight bloom, a brief soft flash, stronger colour and a
        controlled impact zoom/shake. Effects feel layered but never
        hide the victim or the action.
   - 3: Some colour or glow is visible, but the kill lacks emphasis.
   - 1: Flat gameplay. No colour, light or impact emphasis.
   - Do NOT reward kill text, SKILLSHOT text, film grain, a dark
     vignette, constant chromatic aberration, step flashing or a
     screen-filling shake. Those are rejected effects.

2. COLOR_HARMONY (1-5)
   - 5: LUT matches the moment (sun = skill/skin highlight,
        warm = finale, greencut = neutral). Skin and spell colours
        are saturated intentionally while highlights stay clean.
   - 3: A LUT is present but generic, or skin/skill colour is dull.
   - 1: Washed out, accidental colours, or crushed/black highlights.
   - Reward readable colour and light, not simply more contrast.

3. MOTION_ENERGY (1-5)
   - 5: Camera speed is smooth and <= 2.5 deg/s. The kill uses a
        readable speed ramp (about 1.35x -> 0.50x -> 1.0x), a soft
        zoom punch and beat-synced cuts. No jerks or step pulses.
   - 3: Motion is present but not rhythmic, or the camera is static.
   - 1: Jerky, reversed or random camera movement.

## What to strengthen
When a shot scores low, prefer colour/light emphasis that makes the
skill or skin VFX pop: highlight bloom, saturation, contrast and a
smooth flash.  Impact zoom or shake may be added only within the caps.
Never ask for text, grain, vignette, constant CA, a step/on-off flash
or an extreme shake.

## Adjustment vocabulary (choose only from these)
- boost_bloom: increase highlight glow around skin/skill VFX
- increase_contrast: deepen readable contrast without crushing highlights
- more_saturation: push colour intensity (cap 1.80)
- stronger_shake: slightly stronger smooth impact shake (cap 1.50)
- stronger_zoom: slightly stronger zoom punch (cap 0.30)

A score of 3 or below means the shot is a low-score shot and should be
strengthened.  A score of 4 or 5 should normally be left alone.
"""


def build_critic_prompt(shot, frame_labels, n_refs=0, compact=False):
    if not isinstance(shot, dict):
        shot = {}
    if isinstance(frame_labels, (list, tuple)):
        frame_labels = [str(label)[:32]
                        for label in frame_labels[:8]]
    elif frame_labels is None:
        frame_labels = []
    else:
        frame_labels = [str(frame_labels)[:32]]
    try:
        n_refs = max(0, min(32, int(n_refs)))
    except (TypeError, ValueError, OverflowError):
        n_refs = 0
    tier = shot.get("ai_tier", "medium")
    if tier not in ("quiet", "medium", "hot"):
        tier = "medium"
    is_skill = bool(shot.get("skillshot"))
    is_final = bool(shot.get("is_finale"))
    try:
        multi = max(1, min(99, int(shot.get(
            "multi_kill_count", 1))))
    except (TypeError, ValueError, OverflowError):
        multi = 1
    ref_note = ""
    if n_refs > 0:
        ref_note = f"""
## Reference frames
After the current shot frames, you also see {n_refs}
janetto / lolnam-style reference frames (REF_0..REF_{n_refs - 1}).
These represent the TARGET AESTHETIC.  Compare the current shot with
them and describe what colour, light, camera or impact emphasis is
missing.  Do not copy banned effects from a reference frame.
"""
    if compact:
        return f"""\
/no_think
Judge one League of Legends montage shot from these frames:
{', '.join(frame_labels)}.
Score 1-5: vividness (skill/skin VFX colour and light), color_harmony,
motion_energy (smooth camera <= 2.5 deg/s). 3 or below = raw gameplay.
Return only JSON with integer scores and a short English reason:
{{"vividness":4,"color_harmony":4,"motion_energy":3,
"adjustments":["boost_bloom"],"reason":"needs more VFX glow"}}
Allowed adjustments: boost_bloom, increase_contrast,
more_saturation, stronger_shake, stronger_zoom.
"""
    return f"""\
/no_think
You are a League of Legends montage editor evaluating frames
from one rendered shot.

Shot context: tier={tier}, skillshot={is_skill},
finale={is_final}, multi_kill={multi}.

## Image order
1. Current shot frames ({', '.join(frame_labels)})
2. Optional janetto / lolnam references (if present)
{ref_note}
{JANETTO_CRITERIA}

Respond with ONLY a JSON object.  Use integers 1-5 for the scores and
only the adjustment names listed above:
{{
  "vividness": 1-5,
  "color_harmony": 1-5,
  "motion_energy": 1-5,
  "adjustments": ["boost_bloom", "more_saturation"],
  "reason": "日本語で短い理由"
}}
"""
