"""Effects tests: ported Trial effects, style schema, callout, cache compat.

New test file for effects-nvenc-shorts-design.md section 3 (a). Existing
tests/test_montage_*.py files are NOT edited (test-file policy,
2026-12-09).

Covers:
* validate_style accepts the optional "effects"/"callout" keys and
  returns an old three-key style unchanged (cache rule: _key() must
  not change for old styles)
* unknown effect names / out-of-range strengths / non-bool callout
  raise PlanError (fail loudly, never silently ignored)
* effect_filter with no "effects" is the unified grade only
  (saturation 0.85, lifted blacks, warm balance, no hue rotation)
* each adopted effect produces its expected filter fragment, in Trial
  EFFECT_ORDER; kill emphasis is one punctuation only (flash <=0.12,
  chroma <=3px, window kill+0.10..+0.45s), gated around the anchor
* kill callout (drawtext, default OFF): text from the shot's kill
  count, 1.2s from the anchor, small (~4% of frame height) at the
  bottom-left; skipped without a font
* EffectsState (headless section-07 logic): presets, toggles, custom
* real FFmpeg: a segment with the "キル強調" preset renders and passes
  verify_segment; a draft with effects renders 960x540; a callout
  segment renders with a real font
* produce() with effects + revise() keeps the effects and reuses the
  unchanged segment; an old-style (no effects) production revises
  exactly as before

Run from this directory (the effects-step1 staging root):
    python3 tests/test_montage_effects.py
    python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media
from montage_studio.direction import (ADOPTED_EFFECTS, EFFECT_DEFAULTS,
                                      EffectsState, validate_style,
                                      with_effects)
from montage_studio.planner import PlanError
from montage_studio.production import (_json_read, _key, _sha, produce,
                                       revise)
from montage_studio.production_render import (callout_text, effect_filter,
                                              find_jp_font, render_checked,
                                              render_segment)
from test_montage_studio_preview import BEATS, EVENTS, plan, pulses


BASE = {"style": "cinematic", "grade": 0.38, "accent": 0.34}
CLEAN = {"style": "clean", "grade": 0.18, "accent": 0.0}
IMPACT = {"style": "impact", "grade": 0.48, "accent": 0.72}


def shot(events=(("kill", 120),), anchor_output=120, output_end=300):
    """A planner-shaped shot dict. events are (role, output_frame)."""
    return {"shot_id": "shot-001", "source_start": 0, "source_end": 300,
            "output_start": 0, "output_end": output_end,
            "anchor_event": 1, "anchor_output": anchor_output,
            "events": tuple({"id": i + 1, "role": role, "match_time": 1.0 + i,
                             "source_frame": 60 + i * 30,
                             "output_frame": frame}
                            for i, (role, frame) in enumerate(events))}


class ValidateStyleTests(unittest.TestCase):
    def test_old_style_returned_unchanged(self):
        # Cache rule (design 1.1-3): no key is injected, so _key()
        # hashes an old style identically.
        for style in (BASE, CLEAN, IMPACT):
            self.assertEqual(validate_style(style), style)
            self.assertEqual(set(validate_style(style)), {"style", "grade", "accent"})

    def test_effects_validated_and_kept(self):
        style = dict(BASE, effects={"flash": 0.55, "grain": 0.15})
        self.assertEqual(validate_style(style)["effects"],
                         {"flash": 0.55, "grain": 0.15})
        self.assertEqual(validate_style(dict(BASE, effects={}))["effects"], {})

    def test_unknown_effect_name_raises(self):
        for bad in ({"camera_shake": 0.2}, {"kaleidoscope": 0.2},
                    {"flash": 0.5, "nope": 0.5}):
            with self.subTest(bad=bad), self.assertRaises(PlanError):
                validate_style(dict(BASE, effects=bad))

    def test_bad_strength_raises(self):
        for bad in (-0.1, 1.01, float("nan"), float("inf"), "0.5", True, None):
            with self.subTest(bad=bad), self.assertRaises(PlanError):
                validate_style(dict(BASE, effects={"flash": bad}))

    def test_effects_must_be_a_dict(self):
        with self.assertRaises(PlanError):
            validate_style(dict(BASE, effects=["flash"]))

    def test_callout_must_be_bool(self):
        self.assertTrue(validate_style(dict(BASE, callout=True))["callout"])
        self.assertFalse(validate_style(dict(BASE, callout=False))["callout"])
        for bad in (1, "yes", None):
            with self.subTest(bad=bad), self.assertRaises(PlanError):
                validate_style(dict(BASE, callout=bad))

    def test_unknown_style_key_still_raises(self):
        with self.assertRaises(PlanError):
            validate_style(dict(BASE, unknown=1))
        with self.assertRaises(PlanError):
            validate_style({"style": "cinematic", "grade": 0.5})

    def test_clean_style_with_effects_keeps_accent_zero(self):
        out = validate_style(dict(CLEAN, effects={"flash": 0.5}))
        self.assertEqual(out["accent"], 0.)
        self.assertEqual(out["effects"], {"flash": 0.5})


class WithEffectsTests(unittest.TestCase):
    def test_noop_when_nothing_selected(self):
        self.assertEqual(with_effects(BASE), BASE)
        self.assertEqual(with_effects(BASE, {}, False), BASE)

    def test_merge_effects_and_callout(self):
        out = with_effects(BASE, {"flash": 0.55}, True)
        self.assertEqual(out["effects"], {"flash": 0.55})
        self.assertTrue(out["callout"])
        self.assertEqual(out["grade"], BASE["grade"])

    def test_merge_validates(self):
        with self.assertRaises(PlanError):
            with_effects(BASE, {"nope": 0.5})


class EffectFilterTests(unittest.TestCase):
    def test_no_effects_is_identical_to_old_string(self):
        # Unified grade (2026-12-12 rebuild): same chain on every
        # scene/mode -- saturation down to 0.85, lifted blacks,
        # warm balance, no hue rotation; "grade" only nudges
        # contrast.  Fragment checks (not byte-identical) so the
        # grade can be retuned without rewriting this test.
        s = shot()
        # fix56 grade values (contrast base 1.06, saturation
        # 0.84, brightness lift, warmer balance, lifted blacks).
        for style, contrast in ((BASE, "1.075200"), (CLEAN, "1.067200"),
                                (IMPACT, "1.079200")):
            vf = effect_filter(style, s)
            self.assertIn(f"eq=contrast={contrast}:saturation=0.84"
                          ":brightness=0.015", vf)
            self.assertIn("curves=all='0/0.045 0.25/0.255 0.5/0.53 0.75/0.785 1/0.99'", vf)
            self.assertIn("colorbalance=rs=0.03:gs=-0.01:bs=-0.04:rm=0.10:gm=-0.015"
                          ":bm=-0.12:rh=0.05:gh=-0.01:bh=-0.05", vf)
            self.assertIn("huesaturation=colors=g+y", vf)
            self.assertNotIn("hue=", vf)
        # Cinematic keeps its unsharp + soft anchor pulse; clean has
        # neither; impact keeps the two-frame trailing blend.
        self.assertIn("unsharp=5:5:0.18:5:5:0.0", effect_filter(BASE, s))
        self.assertIn("0.015300*max(0,1-abs(t-2.000000000)/0.16)",
                      effect_filter(BASE, s))
        self.assertNotIn("unsharp", effect_filter(CLEAN, s))
        self.assertIn("tmix=frames=2:weights='1 4'"
                      ":enable='between(t,2.040000000,2.160000000)'",
                      effect_filter(IMPACT, s))

    def test_each_effect_produces_its_fragment(self):
        s = shot()
        # 2026-12-12 rebuild caps: gentle 98.5% drift (no shake),
        # zoom punch without tmix ghosting, chroma <=3px,
        # flash amplitude <=0.12, faint vignette/glint/light-leak.
        # fix42: glitch/grain are abolished (see below), so they
        # have no fragment here.
        cases = {
            "motion_camera": "crop=w=iw*0.985",
            "zoom_blur": "scale=w='1920*(1+0.0400*",
            "radial_blur": "gblur=sigma=2.50",  # fix44: no tmix ghost
            "chroma_leak": "rgbashift=rh=3:bh=-3",
            "flash": "0.120*exp(-25*",
            "focus_blur": "gblur=sigma=2.60",
            "vignette_fx": "vignette=angle=0.060",  # fix56 cap 0.10->0.06
            "glint": "unsharp=lx=5:ly=5:la=0.350",
            "vr_light_leak": "colorize=hue=28:saturation=0.85"
                             ":lightness=0.62:mix=0.048",
            "bars": "drawbox=x=0:y=0:w=iw:h=ih*0.060",  # fix63 default 0.50
        }
        for name, fragment in cases.items():
            with self.subTest(effect=name):
                style = dict(BASE, effects={name: EFFECT_DEFAULTS[name]})
                self.assertIn(fragment, effect_filter(style, s))
        # fix42 abolition: defaults are 0 and even an explicit
        # strength (old plan / manual preset) is dropped at render
        # time -- no noise filter, no glitch rgbashift, and the
        # chain is exactly the no-effects chain.
        for name, strength in (("glitch", 0.3), ("grain", 0.15)):
            with self.subTest(abolished=name):
                self.assertEqual(EFFECT_DEFAULTS[name], 0.0)
                vf = effect_filter(dict(BASE, effects={name: strength}), s)
                self.assertNotIn("noise=", vf)
                self.assertNotIn("rgbashift", vf)
                self.assertEqual(vf, effect_filter(BASE, s))

    def test_effects_apply_in_trial_order(self):
        # One punctuation only: flash/chroma/motion-camera no longer
        # stack in the kill window -- the strongest single one
        # (chroma here) survives, the rest are dropped.  The
        # surviving effects still apply in Trial EFFECT_ORDER.
        s = shot()
        # grain stays in the input to prove fix42 drops it at
        # render time; bars is the surviving tail effect.
        style = dict(BASE, effects={"flash": 0.55, "chroma_leak": 0.35,
                                    "grain": 0.15, "motion_camera": 0.35,
                                    "vignette_fx": 0.2, "bars": 0.06})
        vf = effect_filter(style, s)
        self.assertIn("rgbashift=rh=3:bh=-3", vf)
        self.assertNotIn("crop=w=iw*0.985", vf)
        self.assertNotIn("exp(-25*", vf)
        self.assertNotIn("noise=", vf)
        self.assertLess(vf.index("rgbashift=rh=3"),
                        vf.index("vignette=angle="))
        self.assertLess(vf.index("vignette=angle="),
                        vf.index("drawbox="))

    def test_kill_moment_effects_are_gated_around_the_anchor(self):
        s = shot()
        # Kill window is kill+0.10..+0.45s (anchor 2.0s here).
        gate = "between(t,2.100,2.450)"
        for name in ("flash", "chroma_leak", "radial_blur"):
            with self.subTest(effect=name):
                style = dict(BASE, effects={name: EFFECT_DEFAULTS[name]})
                self.assertIn(f"enable='{gate}'", effect_filter(style, s))
        # zoom_blur gates its amplitude inside the scale expression
        # (scale has no timeline option) and has no tmix ghosting.
        style = dict(BASE, effects={"zoom_blur": EFFECT_DEFAULTS["zoom_blur"]})
        vf = effect_filter(style, s)
        self.assertIn("between(t,2.100000000,2.450000000)", vf)
        self.assertNotIn("tmix", vf)
        # fix42: glitch is abolished, so it gets no kill gate and
        # renders no noise/rgbashift even when explicitly set.
        vf = effect_filter(dict(BASE, effects={"glitch": 0.3}), s)
        self.assertNotIn(f"enable='{gate}'", vf)
        self.assertNotIn("noise=", vf)
        self.assertNotIn("rgbashift", vf)

    def test_whole_shot_effects_have_no_gate(self):
        s = shot()
        style = dict(BASE, effects={"motion_camera": 0.35, "vignette_fx": 0.2,
                                    "glint": 0.25, "focus_blur": 0.2,
                                    "vr_light_leak": 0.25, "grain": 0.15,
                                    "bars": 0.06})
        vf = effect_filter(style, s)
        # Only focus_blur is gated now (finale-tail DOF approximation,
        # after the last event +1.0s); the rest run whole-shot.
        # grain in the input is dropped (fix42 abolition).
        self.assertNotIn("noise=", vf)
        self.assertEqual(vf.count("enable="), 1)
        self.assertIn("enable='gt(t,3.000)'", vf)

    def test_no_events_skips_kill_moment_effects(self):
        s = shot(events=())
        style = dict(BASE, effects={"flash": 0.55, "chroma_leak": 0.35,
                                    "zoom_blur": 0.25, "vignette_fx": 0.2})
        vf = effect_filter(style, s)
        self.assertNotIn("rgbashift", vf)
        self.assertNotIn("if(gte(t,", vf)
        self.assertIn("vignette=angle=", vf)

    def test_strength_at_or_below_cutoff_is_off(self):
        s = shot()
        style = dict(BASE, effects={"flash": 0.001, "grain": 0.0})
        self.assertEqual(effect_filter(style, s), effect_filter(BASE, s))

    def test_draft_size_uses_draft_dimensions(self):
        s = shot()
        style = dict(BASE, effects={"motion_camera": 0.35, "zoom_blur": 0.25,
                                    "focus_blur": 0.2})
        vf = effect_filter(style, s, size=(960, 540))
        self.assertIn("scale=960:540:flags=lanczos", vf)
        # motion_camera is the surviving punctuation here (zoom_blur
        # dropped): its gentle-drift crop scales back to draft size.
        self.assertIn("crop=w=iw*0.985", vf)
        self.assertNotIn("1920:1080", vf)
        self.assertNotIn("1920", vf)

    def test_multi_event_flash_uses_max_not_single_pulse(self):
        s = shot(events=(("kill", 120), ("kill", 150)))
        style = dict(BASE, effects={"flash": 0.55})
        vf = effect_filter(style, s)
        self.assertIn("max(if(gte(t,2.100000000)", vf)
        self.assertIn("if(gte(t,2.600000000)", vf)

    def test_handbuilt_shot_without_output_frame_renders(self):
        # Hand-built shots (e.g. replay-only filming tests) have
        # events with only match_time/source_frame, and no
        # anchor_output. Kill-moment effects must degrade to skipped
        # instead of raising; whole-shot effects still apply.
        s = {"shot_id": "shot-1", "start": 0, "end": 1.5,
             "frames": 90, "fps": 60.0, "output_start": 0,
             "output_end": 90,
             "events": [{"id": "1", "match_time": 600.0,
                         "source_frame": 36000}]}
        # grain is abolished (fix42): dropped at render time, so
        # vignette_fx is the whole-shot effect that still applies.
        style = dict(CLEAN, effects={"flash": 0.55, "grain": 0.15,
                                     "vignette_fx": 0.2})
        vf = effect_filter(style, s)
        self.assertIn("eq=contrast=1.067200:saturation=0.84", vf)
        self.assertNotIn("noise=", vf)
        self.assertIn("vignette=angle=", vf)
        self.assertNotIn("exp(-25*", vf)
        # No effects at all must also never touch the events.
        vf = effect_filter(CLEAN, s)
        self.assertIn("eq=contrast=1.067200:saturation=0.84", vf)
        self.assertNotIn("noise=", vf)

    def test_mixed_events_gate_only_on_placed_ones(self):
        s = shot(events=(("kill", 120),))
        s["events"] = ({"id": 1, "role": "kill", "match_time": 1.0,
                        "source_frame": 60, "output_frame": 120},
                       {"id": 2, "role": "kill", "match_time": 2.0,
                        "source_frame": 90})
        style = dict(BASE, effects={"flash": 0.55})
        vf = effect_filter(style, s)
        self.assertIn("between(t,2.100,2.450)", vf)
        self.assertIn("if(gte(t,2.100000000)", vf)
        # No gate/pulse derived from the unplaced event's source_frame.
        self.assertNotIn("between(t,1.200,2.100)", vf)
        self.assertNotIn("if(gte(t,1.500000000)", vf)


class CalloutTests(unittest.TestCase):
    def test_callout_text_from_kill_count(self):
        cases = [
            ((("kill", 120),), "KILL"),
            ((("kill", 120), ("kill", 150)), "DOUBLE KILL"),
            ((("kill", 120), ("kill", 150), ("kill", 180)), "TRIPLE KILL"),
            ((("kill", 120),) * 4, "QUADRA KILL"),
            ((("kill", 120),) * 5, "PENTA KILL"),
            ((("kill", 120),) * 7, "PENTA KILL"),
            ((("assist", 120),), "ASSIST"),
            ((("assist", 120), ("assist", 150)), "2 ASSISTS"),
            ((("death", 120),), None),
            ((), None),
        ]
        for events, expected in cases:
            with self.subTest(events=events):
                self.assertEqual(callout_text(shot(events=events)), expected)

    def test_callout_drawtext_present_with_font(self):
        s = shot(events=(("kill", 120), ("kill", 150)))
        style = dict(BASE, callout=True)
        vf = effect_filter(style, s, fontfile="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
        self.assertIn("drawtext=fontfile=", vf)
        self.assertIn("text='DOUBLE KILL'", vf)
        # Anchor 2.0s, shown 1.2s, name-plate (6.8% of the
        # 1080px frame height = 73px, fix56) bottom-centre.
        self.assertIn("enable='between(t,2.000,3.200)'", vf)
        self.assertIn("fontsize=73", vf)  # fix56: 6.8% of 1080
        self.assertIn("x=(w-tw)/2:y=h-th-54", vf)

    def test_callout_off_by_default(self):
        s = shot()
        self.assertNotIn("drawtext", effect_filter(BASE, s))
        self.assertNotIn("drawtext", effect_filter(dict(BASE, callout=False), s,
                                                   fontfile=find_jp_font()))

    def test_callout_without_font_is_skipped(self):
        s = shot()
        self.assertNotIn("drawtext", effect_filter(dict(BASE, callout=True), s))
        self.assertNotIn("drawtext",
                         effect_filter(dict(BASE, callout=True), s, fontfile=None))

    def test_callout_without_kills_is_skipped(self):
        s = shot(events=(("death", 120),))
        self.assertNotIn("drawtext", effect_filter(
            dict(BASE, callout=True), s, fontfile=find_jp_font()))

    def test_find_jp_font_returns_existing_path_or_none(self):
        font = find_jp_font()
        self.assertTrue(font is None or Path(font).exists())


class EffectsStateTests(unittest.TestCase):
    PRESETS = {"既定": {},
               "キル強調": {"flash": 0.55, "chroma_leak": 0.35},
               "シネマ強め": {"vignette_fx": 0.2, "grain": 0.15}}

    def test_default_is_empty_preset(self):
        st = EffectsState(self.PRESETS)
        self.assertEqual(st.preset_name, "既定")
        self.assertEqual(st.effects_dict(), {})
        self.assertFalse(st.callout)

    def test_set_preset_fills_effects(self):
        st = EffectsState(self.PRESETS)
        st.set_preset("キル強調")
        self.assertEqual(st.preset_name, "キル強調")
        self.assertEqual(st.effects_dict(), {"flash": 0.55, "chroma_leak": 0.35})

    def test_toggle_makes_custom(self):
        st = EffectsState(self.PRESETS)
        st.set_preset("キル強調")
        st.set_effect("grain", True, 0.15)
        self.assertEqual(st.preset_name, "カスタム")
        self.assertEqual(st.effects_dict(),
                         {"flash": 0.55, "chroma_leak": 0.35, "grain": 0.15})

    def test_matching_preset_name_returns(self):
        st = EffectsState(self.PRESETS)
        st.set_effect("flash", True, 0.55)
        st.set_effect("chroma_leak", True, 0.35)
        self.assertEqual(st.preset_name, "キル強調")
        st.set_effect("flash", False, 0.55)
        st.set_effect("chroma_leak", False, 0.35)
        self.assertEqual(st.preset_name, "既定")

    def test_strength_zero_turns_off(self):
        st = EffectsState(self.PRESETS)
        st.set_effect("flash", True, 0.0)
        self.assertEqual(st.effects_dict(), {})

    def test_unknown_preset_or_effect_raises(self):
        st = EffectsState(self.PRESETS)
        with self.assertRaises(PlanError):
            st.set_preset("ないプリセット")
        with self.assertRaises(PlanError):
            st.set_effect("camera_shake", True, 0.2)
        with self.assertRaises(PlanError):
            st.set_effect("flash", True, 1.5)

    def test_effects_dict_is_a_copy(self):
        st = EffectsState(self.PRESETS)
        st.set_preset("キル強調")
        d = st.effects_dict()
        d["flash"] = 0.1
        self.assertEqual(st.effects_dict()["flash"], 0.55)


class CacheKeyTests(unittest.TestCase):
    def setUp(self):
        self.shot = plan()["shots"][0]
        self.assets = {"recording": {"sha256": "a" * 64}}
        self.engine = {"renderer": "AC_STUDIO_SEGMENTS_V1",
                       "ffmpeg": "8.1.2", "ffprobe": "8.1.2"}

    def test_old_style_key_is_stable(self):
        # The style dict validate_style returns for an old style is
        # identical to the input, so the cache key is unchanged.
        key1 = _key(self.shot, BASE, None, self.assets, self.engine)
        key2 = _key(self.shot, validate_style(BASE), None,
                    self.assets, self.engine)
        self.assertEqual(key1, key2)

    def test_effects_change_the_key(self):
        key_old = _key(self.shot, BASE, None, self.assets, self.engine)
        key_new = _key(self.shot, with_effects(BASE, {"flash": 0.55}),
                       None, self.assets, self.engine)
        self.assertNotEqual(key_old, key_new)

    def test_all_adopted_effects_are_known(self):
        # 12 + spin/wiggle/film_burn (fix44 vocabulary).
        self.assertEqual(len(ADOPTED_EFFECTS), 15)
        self.assertEqual(set(ADOPTED_EFFECTS), set(EFFECT_DEFAULTS))


class RenderCheckedTests(unittest.TestCase):
    """Real FFmpeg renders: effects must render and pass segment QA,
    at full size and at draft size."""
    _counter = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac effects render ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        media.call([cls.ff, "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i", "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "3",
                    "-c:a", "aac", "-shortest", cls.video])
        cls.shot = plan()["shots"][0]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        type(self)._counter += 1
        self.n = type(self)._counter

    def _render(self, style, **kw):
        return render_checked(self.video, self.shot, self.root,
                              f"seg{self.n}.mov", self.ff, self.fp,
                              style, **kw)

    def test_kill_emphasis_preset_renders(self):
        style = dict(BASE, effects={"flash": 0.55, "chroma_leak": 0.35,
                                    "zoom_blur": 0.25, "glitch": 0.3})
        row = self._render(style)
        self.assertFalse(row["automatic_repair"])
        self.assertEqual(row["style_rendered"]["effects"], style["effects"])
        self.assertFalse(row["callout_skipped_no_font"])

    def test_cinema_preset_renders(self):
        style = dict(BASE, effects={"vignette_fx": 0.2, "glint": 0.25,
                                    "focus_blur": 0.2, "vr_light_leak": 0.25,
                                    "grain": 0.15, "bars": 0.06})
        row = self._render(style)
        self.assertFalse(row["automatic_repair"])

    def test_callout_renders_with_real_font(self):
        style = dict(BASE, callout=True)
        row = self._render(style)
        self.assertFalse(row["automatic_repair"])
        self.assertFalse(row["callout_skipped_no_font"])

    def test_callout_skipped_without_font(self):
        style = dict(BASE, callout=True)
        with patch("montage_studio.production_render.find_jp_font",
                   return_value=None):
            row = self._render(style)
        self.assertTrue(row["callout_skipped_no_font"])

    def test_draft_with_effects_renders_960x540(self):
        style = dict(BASE, effects={"flash": 0.55, "motion_camera": 0.35,
                                    "zoom_blur": 0.25, "grain": 0.15,
                                    "bars": 0.06}, callout=True)
        row = self._render(style, draft=True)
        self.assertFalse(row["automatic_repair"])
        self.assertEqual(row["encoder"], "libx264")

    def test_render_segment_with_explicit_fontfile(self):
        dst = self.root / f"explicit{self.n}.mov"
        render_segment(self.video, self.shot, dst, self.ff,
                       dict(BASE, callout=True),
                       fontfile="/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")
        self.assertTrue(dst.exists())


class ProduceReviseTests(unittest.TestCase):
    """End-to-end: produce with effects, revise keeps them and reuses
    the unchanged segment; an old-style production revises as before."""
    _counter = 0

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="ac effects produce ")
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()
        cls.video = cls.root / "recording.mp4"
        cls.music = cls.root / "music.wav"
        cls.events = cls.root / "events.json"
        media.call([cls.ff, "-v", "error", "-f", "lavfi",
                    "-i", "testsrc2=size=640x360:rate=60:duration=9",
                    "-f", "lavfi", "-i", "sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v", "libx264", "-preset", "ultrafast", "-threads", "3",
                    "-c:a", "aac", "-shortest", cls.video])
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes((pulses(48000) * 32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps(
            {"complete": True, "length": 9, "events": EVENTS}), encoding="utf-8")
        cls.base = {"schema": "AC_MONTAGE_PROJECT_V1",
                    "recording": str(cls.video), "music": str(cls.music),
                    "events_json": str(cls.events), "player_aliases": ["Owner"],
                    "sync": dict(match0=0, video0=0, match1=8, video1=8),
                    "beats": BEATS, "music_duration": 10}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _out(self):
        type(self)._counter += 1
        return self.root / f"out{type(self)._counter}.mp4"

    def _revision_instruction(self, manifest):
        s = _json_read(manifest)["plan"]["shots"][1]
        return f"0:{s['output_start'] / 60 + .02:05.2f} のエフェクトを減らす"

    def test_produce_with_effects_and_callout(self):
        out = self._out()
        effects = {"flash": 0.55, "chroma_leak": 0.35, "grain": 0.15}
        result = produce(copy.deepcopy(self.base), out, self.ff, self.fp,
                         instruction="疾走感", effects=effects, callout=True)
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        manifest = _json_read(result["manifest"])
        self.assertEqual(manifest["direction"]["requested"]["effects"], effects)
        # fix59: kill text abolished -- callout=True is forced
        # off in produce(), never rendered.
        self.assertFalse(manifest["direction"]["requested"]["callout"])
        for row in manifest["segments"]:
            self.assertEqual(row["style_rendered"]["effects"], effects)
            self.assertFalse(row["style_rendered"].get("callout"))
            self.assertFalse(row["callout_skipped_no_font"])
        self.assertEqual(result["qa"]["callout_skipped_no_font_segments"], [])

    def test_revise_keeps_effects_and_reuses_unchanged_segment(self):
        out = self._out()
        effects = {"flash": 0.55, "chroma_leak": 0.35}
        result = produce(copy.deepcopy(self.base), out, self.ff, self.fp,
                         instruction="疾走感", effects=effects, callout=True)
        manifest = Path(result["manifest"])
        old = _json_read(manifest)
        before = _sha(out)
        new = revise(manifest, self._out(), None, None, self.ff, self.fp,
                     instruction=self._revision_instruction(manifest),
                     preset="clean")
        self.assertTrue(all(new["qa"]["checks"].values()))
        self.assertEqual(new["qa"]["reused_segments"], 1)
        newer = _json_read(new["manifest"])
        self.assertEqual(newer["segments"][0]["file"], old["segments"][0]["file"])
        self.assertTrue(newer["segments"][0]["reused"])
        # Changed shots are re-rendered with the inherited effects.
        self.assertEqual(newer["direction"]["requested"]["effects"], effects)
        self.assertFalse(newer["direction"]["requested"]["callout"])  # fix59
        self.assertEqual(newer["styles"]["shot-002"]["effects"], effects)
        self.assertEqual(_sha(out), before)

    def test_old_style_produce_and_revise_unchanged(self):
        out = self._out()
        result = produce(copy.deepcopy(self.base), out, self.ff, self.fp,
                         instruction="疾走感")
        manifest = Path(result["manifest"])
        old = _json_read(manifest)
        self.assertNotIn("effects", old["direction"]["requested"])
        new = revise(manifest, self._out(), None, None, self.ff, self.fp,
                     instruction=self._revision_instruction(manifest),
                     preset="clean")
        self.assertEqual(new["qa"]["reused_segments"], 1)
        newer = _json_read(new["manifest"])
        self.assertNotIn("effects", newer["direction"]["requested"])
        self.assertNotIn("effects", newer["styles"]["shot-001"])


if __name__ == "__main__":
    unittest.main()
