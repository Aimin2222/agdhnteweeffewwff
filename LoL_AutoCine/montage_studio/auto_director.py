"""fix74: file + music only one-click automation (pure logic).

The user picks the material file(s) and drops the music;
everything else is decided here / by the existing pipeline:

* music section: ``music_section_auto`` -> climax/drop-driven
  ``choose_music_section`` sized to the clip length (project.py)
* beat sync (音ハメ): climax alignment + beat analysis
  (music.py / planner.py), kill anchors on strong beats
* acceleration / slow: presentation speed ramps -- slow into
  the kill, compensation plateau above 1.0x repays the frames
  (presentation.speed_breakpoints), rationed by auto_judgment
* skill emphasis: highlight glow / impact boost on skill and
  kill moments (presentation.build_impact), one hero effect
  per shot chosen by music (auto_judgment)
* camera: per-scene auto choice, internal Hermite curve on
  quasi-dense linear keys (sequence_capture fix74)

This module only pins the *settings* to automatic; it does not
reimplement any of the above.  External tools (lolnam-style
game-side recording etc.) may be used internally, but the user
never configures them.
"""
from __future__ import annotations

# Settings forced for the file+music-only flow.  Keys match the
# desktop values dict / preset values where they exist.
AUTO_DIRECTOR_FORCED = {
    "mode": "auto",                # おまかせ
    "scene_scope": "auto",         # kills first, assists if short
    "music_section_auto": True,    # section from clip length
    "climax_align": True,          # 音ハメ: finale on the drop
    "effects_preset": "おまかせ",   # per-shot hero effect by music
    "encoder_policy": "auto",      # NVENC when available
    "multiangle": True,
    "replayonly": True,
    "callout": False,              # kill text abolished (fix59)
}

# Filled only when absent/blank: kill lead-in/out (fix72).
AUTO_DIRECTOR_DEFAULTS = {
    "lead_in_sec": 4.0,  # fix76
    "lead_out_sec": 1.5,
    "music_start": "0",
    "music_duration": "",
    "instruction": "",
}

AUTO_DIRECTOR_LOG_JA = (
    "ワンクリック自動化：ファイルと音楽だけで制作します"
    "（音楽区間・音ハメ・加速/スロー・スキル強調・カメラは自動）")


def apply_file_music_only_defaults(values):
    """Return a copy of ``values`` pinned to full automation.

    Forced keys always win (a stale preset must not smuggle
    manual settings into the one-click flow); defaults only
    fill absent/blank fields.  Material paths, output folder
    and output mode are the user's and are never touched."""
    if not isinstance(values, dict):
        raise ValueError("values は dict で指定してください")
    out = dict(values)
    for key, value in AUTO_DIRECTOR_DEFAULTS.items():
        if out.get(key) in (None, ""):
            out[key] = value
    out.update(AUTO_DIRECTOR_FORCED)
    return out
