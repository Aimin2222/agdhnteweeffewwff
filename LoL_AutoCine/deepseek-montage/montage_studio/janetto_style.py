"""Janetto-style aesthetic reference for VLM critic (fix88/89)."""
from __future__ import annotations

JANETTO_CRITERIA = """\
## Janetto-style montage criteria

1. VIVIDNESS (1-5):
   - 5: Skill VFX glow (bloom). Kill moment has white flash
         + chromatic aberration + zoom punch simultaneously.
   - 3: Visible but not layered; only one effect at a time.
   - 1: Flat, no visual punch. Looks like raw gameplay.

2. COLOR_HARMONY (1-5):
   - 5: LUT matches scene mood (warm=finale, sun=skillshot,
         greencut=neutral). Saturation is intentional.
   - 3: LUT present but generic.
   - 1: Colors look accidental or washed out.

3. MOTION_ENERGY (1-5):
   - 5: Camera moves <=2.5 deg/s. Speed ramp: 1.35x->0.5x
         at kill->1.0x settle. Beat-synced cuts. Zoom breath.
   - 3: Some motion but not rhythmic.
   - 1: Static or jerky camera.

## Adjustment vocabulary (choose from these)
- boost_bloom: increase highlight glow (skin/skill VFX)
- increase_contrast: deepen shadows, pop highlights
- more_saturation: push color intensity (cap 1.8)
- stronger_shake: add impact shake at kill (cap 2.0)
- stronger_zoom: increase zoom punch (cap 0.30)
"""


def build_critic_prompt(shot, frame_labels, n_refs=0):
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
janetto-style reference frames (REF_0..REF_{n_refs - 1}).
These represent the TARGET AESTHETIC.
Compare current shot against them and describe what's missing.
"""
    return f"""\
You are a League of Legends montage editor evaluating frames
from one shot.

Shot context: tier={tier}, skillshot={is_skill},
finale={is_final}, multi_kill={multi}.

## Image order
1. Current shot frames ({', '.join(frame_labels)})
2. Optional janetto references (if present)
{ref_note}
{JANETTO_CRITERIA}

Respond with ONLY a JSON object:
{{
  "vividness": 1-5,
  "color_harmony": 1-5,
  "motion_energy": 1-5,
  "adjustments": ["boost_bloom", ...],
  "missing_vs_ref": "janetto参照と比べて足りないもの",
  "reason": "日本語で理由"
}}
"""