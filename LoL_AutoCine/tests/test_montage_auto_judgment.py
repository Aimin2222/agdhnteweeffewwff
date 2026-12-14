"""Step 4: automatic-judgment defaults (combined design 4.3 / 8.1).

New tests only; existing test files are untouched.  Covers:
- build_auto_judgment(): quiet / medium / hot tiers from music
  energy, BPM, multi-kill, finale and climax alignment; per-shot
  effect caps; determinism; structured (AI-editable) output;
- styles_for_plan(): auto per-shot effects, manual mode unchanged,
  auto+manual conflict, preview/production share one calculation;
- prepare() attaches plan["auto_judgment"];
- GUI defaults: effects おまかせ, music-section auto ON, manual
  section edit turns auto off, song selection starts analysis and
  the main-screen summary updates, preset おまかせ/既定 distinction;
- preset defaults (oneclick) and music_auto_summary_text().
"""
import copy
import json
import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from montage_studio import media, project
from montage_studio.auto_judgment import (
    AUTO_EFFECTS_NAME, MAX_EFFECTS_PER_SHOT, SCHEMA,
    build_auto_judgment, styles_for_plan,
)
from montage_studio.climax import ClimaxResult, music_auto_summary_text
from montage_studio.desktop import EFFECT_PRESETS, Studio
from montage_studio.direction import EFFECT_DEFAULTS, EffectsState
from montage_studio.music import MusicAnalysis
from montage_studio.oneclick import validate_preset_values
from montage_studio.planner import PlanError, Preferences

BASE_STYLE = {"style": "cinematic", "grade": 0.55, "accent": 0.45}  # fix63


def _shot(index, anchor_frame, roles, climax_aligned=False):
    events = [{"id": str(index * 10 + j + 1), "role": role,
               "match_time": float(index * 10 + j),
               "source_frame": anchor_frame, "output_frame": anchor_frame}
              for j, role in enumerate(roles)]
    return {
        "shot_id": f"shot-{index + 1:03d}",
        "source_start": max(0, anchor_frame - 60),
        "source_end": anchor_frame + 60,
        "output_start": max(0, anchor_frame - 60),
        "output_end": anchor_frame + 60,
        "anchor_event": events[-1]["id"],
        "anchor_output": anchor_frame,
        "events": events,
        "camera": {"scene_keyframes": [
            {"time": 0.0, "yaw": 10.0, "zoom": 4.0, "fov": 0.0}]},
        "grade": 0.28,
        "climax_aligned": climax_aligned,
    }


def _plan():
    # Shot 1: quiet single kill at 1s.  Shot 2: medium at 5s.
    # Shot 3: hot double-kill finale on the drop at 9s.
    energy = [0.15] * 6 + [0.55] * 8 + [0.95] * 10
    return {
        "schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
        "duration_frames": 660, "output_mode": "horizontal",
        "shots": [_shot(0, 60, ["kill"]),
                  _shot(1, 300, ["kill"]),
                  _shot(2, 540, ["kill", "kill"], climax_aligned=True)],
        "music_analysis": {"bpm": 140.0, "tempo_map": [[0.0, 140.0]],
                           "start_seconds": 12.0},
        "climax_analysis": {
            "method": "ENERGY_RISE_PLATEAU", "drop_time": 9.0,
            "climax_start": 9.5, "peak_energy": 0.95,
            "confidence": 0.9, "used_for_finale": True,
            "energy": energy},
        "music_section": {"mode": "AUTO", "start": 12.0,
                          "duration": 20.0, "reason": "自動選択"},
    }


class BuildAutoJudgmentTestCase(unittest.TestCase):
    def test_tiers_from_energy_bpm_multi_and_finale(self):
        judgment = build_auto_judgment(_plan())
        tiers = [row["tier"] for row in judgment["shots"]]
        self.assertEqual(tiers, ["quiet", "medium", "hot"])
        self.assertEqual(judgment["summary"]["tier_counts"],
                         {"quiet": 1, "medium": 1, "hot": 1})
        finale = judgment["shots"][2]
        self.assertTrue(finale["multi_kill"])
        self.assertTrue(finale["is_final"])
        self.assertTrue(finale["climax_aligned"])
        self.assertEqual(finale["kill_count"], 2)
        self.assertIn("複数キル", " ".join(finale["reasons"]))
        self.assertIn("最終ショット", finale["reasons"])

    def test_quiet_shot_has_no_strong_kill_moment_effect(self):
        quiet = build_auto_judgment(_plan())["shots"][0]
        for strong in ("flash", "glitch", "zoom_blur", "chroma_leak",
                       "radial_blur", "motion_camera", "vignette_fx"):
            self.assertNotIn(strong, quiet["effects"])
        # At most a faint sharpening; colour/glow/haze carry it.
        self.assertLessEqual(set(quiet["effects"]), {"glint"})

    def test_effect_caps_and_strength_range(self):
        # Exactly one kill punctuation per shot (2026-12-12):
        # flash / chroma / glint are never stacked, and glitch,
        # blur, shake and the dark vignette are out of auto mode.
        punctuation = {"flash", "chroma_leak", "glitch", "zoom_blur",
                       "radial_blur", "motion_camera"}
        for row in build_auto_judgment(_plan())["shots"]:
            self.assertLessEqual(len(row["effects"]),
                                 MAX_EFFECTS_PER_SHOT)
            self.assertLessEqual(
                len(punctuation & set(row["effects"])), 1)
            for banned in ("glitch", "zoom_blur", "radial_blur",
                           "motion_camera", "vignette_fx",
                           "focus_blur"):
                self.assertNotIn(banned, row["effects"])
            for name, strength in row["effects"].items():
                self.assertGreater(strength, 0)
                self.assertLessEqual(strength, EFFECT_DEFAULTS[name])
            # Reference-level strengths: flash stays small (the
            # render caps its amplitude at 0.12) and chroma at
            # the 0.08 recipe (render caps it at 3px).
            if "flash" in row["effects"]:
                self.assertLessEqual(row["effects"]["flash"], 0.20)
            if "chroma_leak" in row["effects"]:
                self.assertLessEqual(row["effects"]["chroma_leak"],
                                     0.08)

    def test_deterministic_and_structured_for_ai_layer(self):
        first = build_auto_judgment(_plan())
        second = build_auto_judgment(_plan())
        self.assertEqual(first, second)
        self.assertEqual(first["schema"], SCHEMA)
        self.assertEqual(first["provider"], "RULES")
        self.assertTrue(first["editable_by_ai"])
        self.assertEqual(first["fallback"], "RULES")
        self.assertEqual(first["inputs"]["music_section"]["mode"],
                         "AUTO")
        for row in first["shots"]:
            for key in ("shot_id", "energy", "bpm", "score", "tier",
                        "effects", "reasons", "camera"):
                self.assertIn(key, row)

    def test_tempo_map_bpm_per_shot(self):
        plan = _plan()
        plan["music_analysis"] = {
            "bpm": 100.0,
            "tempo_map": [[0.0, 100.0], [4.0, 160.0]]}
        rows = build_auto_judgment(plan)["shots"]
        self.assertEqual(rows[0]["bpm"], 100.0)
        self.assertEqual(rows[1]["bpm"], 160.0)
        self.assertEqual(rows[2]["bpm"], 160.0)

    def test_missing_energy_uses_neutral_default(self):
        plan = _plan()
        plan["climax_analysis"] = {"method": "ENERGY_UNAVAILABLE",
                                   "energy": []}
        row = build_auto_judgment(plan)["shots"][0]
        self.assertEqual(row["energy"], 0.5)
        self.assertEqual(row["energy_source"], "neutral_default")


class StylesForPlanTestCase(unittest.TestCase):
    def test_auto_styles_differ_per_shot(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        styles, judgment = styles_for_plan(
            plan, BASE_STYLE, callout=True, effects_auto=True)
        self.assertIs(judgment, plan["auto_judgment"])
        # Per-shot variation (fix44): the effect menu and the
        # chosen main accent differ across shots instead of
        # stacking the same set everywhere.
        self.assertNotEqual(styles["shot-001"]["effects"],
                            styles["shot-002"]["effects"])
        chosen = [tuple(s["presentation"]["selection"]["chosen"])
                  for s in styles.values()]
        self.assertGreater(len(set(chosen)), 1)
        for style in styles.values():
            sel = style["presentation"]["selection"]
            self.assertLessEqual(len(sel["chosen"]), sel["budget"])
            self.assertLessEqual(len(style["effects"]), 1)
        # Finale: at most one small punctuation effect; the
        # linger is camera pull-back + fade + glow, so no
        # focus blur / glitch / stacked effects on the finale.
        finale_effects = styles["shot-003"]["effects"]
        self.assertLessEqual(len(finale_effects), 1)
        if "flash" in finale_effects:
            self.assertLessEqual(finale_effects["flash"], 0.20)
        # Unified grade + glow ride in every auto presentation.
        for style in styles.values():
            pres = style["presentation"]
            self.assertEqual(pres["grade"]["name"], "unified")
            self.assertEqual(pres["grade"]["hue"], 0.0)
            self.assertIn("glow", pres)
            self.assertIn(pres["transition"]["name"],
                          ("fade", "dissolve"))
        self.assertTrue(all(s["callout"] for s in styles.values()))

    def test_preview_and_production_share_calculation(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        first, _ = styles_for_plan(plan, BASE_STYLE, effects_auto=True)
        second, _ = styles_for_plan(copy.deepcopy(plan), BASE_STYLE,
                                    effects_auto=True)
        self.assertEqual(first, second)

    def test_manual_mode_unchanged(self):
        effects = {"flash": 0.55, "chroma_leak": 0.35}
        styles, judgment = styles_for_plan(
            _plan(), BASE_STYLE, effects=effects, callout=False)
        self.assertIsNone(judgment)
        self.assertTrue(all(s["effects"] == effects
                            for s in styles.values()))

    def test_auto_plus_manual_conflict_raises(self):
        with self.assertRaises(PlanError):
            styles_for_plan(_plan(), BASE_STYLE,
                            effects={"flash": 0.5}, effects_auto=True)


class DefaultsTestCase(unittest.TestCase):
    def test_effects_state_auto_default(self):
        state = EffectsState(EFFECT_PRESETS)
        self.assertEqual(state.preset_name, AUTO_EFFECTS_NAME)
        self.assertTrue(state.is_auto)
        self.assertEqual(state.effects_dict(), {})
        state.set_effect("flash", True, 0.55)
        self.assertEqual(state.preset_name, "カスタム")
        self.assertFalse(state.is_auto)
        state.set_preset("既定")
        self.assertFalse(state.is_auto)
        state.set_preset(AUTO_EFFECTS_NAME)
        self.assertTrue(state.is_auto)

    def test_effects_state_without_auto_keeps_old_default(self):
        state = EffectsState({"既定": {}, "キル強調": {"flash": 0.55}})
        self.assertEqual(state.preset_name, "既定")
        self.assertFalse(state.is_auto)

    def test_preset_defaults_are_auto(self):
        values = validate_preset_values({})
        self.assertEqual(values["effects_preset"], AUTO_EFFECTS_NAME)
        self.assertTrue(values["music_section_auto"])
        # Explicit old values are preserved, never upgraded silently.
        old = validate_preset_values(
            {"effects_preset": "既定", "music_section_auto": False})
        self.assertEqual(old["effects_preset"], "既定")
        self.assertFalse(old["music_section_auto"])

    def test_post_kill_tail_default_standard_fix63(self):
        # fix63 standard take: pre 1.5s / post 1.2s; only the
        # finale keeps its longer linger cap.
        self.assertEqual(Preferences().pre, 1.5)
        self.assertEqual(Preferences().post, 1.2)

    def test_music_auto_summary_text(self):
        result = ClimaxResult(method="ENERGY_RISE_PLATEAU",
                              drop_time=42.0, climax_start=43.0)
        analysis = SimpleNamespace(bpm=128.0, beats=(0.5, 1.0),
                                   tempo_map=())
        text = music_auto_summary_text(result, analysis)
        self.assertIn("BPM 128.0", text)
        self.assertIn("盛り上がり 0:42.0", text)
        self.assertIn("ビートに合わせて", text)
        flat = music_auto_summary_text(
            ClimaxResult(method="NO_CLEAR_CLIMAX"), analysis)
        self.assertIn("はっきりした盛り上がりなし", flat)


class PrepareAutoJudgmentTestCase(unittest.TestCase):
    """prepare() attaches the structured judgment to every plan."""

    def test_prepare_attaches_auto_judgment(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        recording = root / "game.mp4"
        music = root / "bgm.mp3"
        recording.write_bytes(b"")
        music.write_bytes(b"")
        manual = root / "manual.json"
        manual.write_text(json.dumps({
            "schema": "AC_MONTAGE_MANUAL_EVENTS_V1", "events": [
                {"id": "m1", "action": "add", "time": 5.0,
                 "killer": "PlayerA", "victim": "Enemy1",
                 "assisters": []},
                {"id": "m2", "action": "add", "time": 6.0,
                 "killer": "PlayerA", "victim": "Enemy2",
                 "assisters": []}]}, ensure_ascii=False),
            encoding="utf-8")
        probe = {"streams": [
            {"codec_type": "video", "duration": "120"},
            {"codec_type": "audio", "duration": "120"}],
            "format": {"duration": "120"}}
        energy = tuple(0.2 if i * 0.5 < 10.0 else 1.0
                       for i in range(60))
        analysis = MusicAnalysis(
            tuple(0.5 * i for i in range(60)), 120.0, 0.9, energy)
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(recording), "music": str(music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(manual),
                "music_start": 0, "music_section_auto": True}
        with patch.object(media, "tools",
                          return_value=("ffmpeg", "ffprobe")), \
                patch.object(media, "probe", return_value=probe), \
                patch.object(media, "decode_pcm",
                             side_effect=media.MediaError("no audio")), \
                patch.object(media, "decode_music",
                             return_value=analysis):
            _v, _m, plan, _ff, _fp, _s = project.prepare(
                proj, progress=lambda s: None)
        judgment = plan["auto_judgment"]
        self.assertEqual(judgment["schema"], SCHEMA)
        self.assertEqual(len(judgment["shots"]), len(plan["shots"]))
        self.assertEqual(judgment["inputs"]["music_section"]["mode"],
                         "AUTO")


@unittest.skipUnless(os.environ.get("DISPLAY"),
                     "GUI defaults need a display")
class GuiDefaultsTestCase(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self._tmp = tempfile.TemporaryDirectory()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        self.addCleanup(self.root.destroy)

    def test_initial_defaults_are_auto(self):
        studio = self.studio
        self.assertTrue(studio.music_section_auto.get())
        self.assertEqual(studio.effects_preset.get(), AUTO_EFFECTS_NAME)
        self.assertTrue(studio.effects_state.is_auto)
        self.assertIn("自動", studio.music_auto_status.get())
        self.assertIs(studio._simple_music_auto_label.master,
                      studio._simple_step4)
        values = studio._collect_preset_values()
        self.assertEqual(values["effects_preset"], AUTO_EFFECTS_NAME)
        self.assertTrue(values["music_section_auto"])

    def test_manual_section_edit_turns_auto_off(self):
        studio = self.studio
        self.assertTrue(studio.music_section_auto.get())
        studio.fields["music_start"].set("12")
        self.assertFalse(studio.music_section_auto.get())
        self.assertIn("OFF", studio.music_section_status.get())

    def test_song_selection_starts_auto_analysis(self):
        studio = self.studio
        song = Path(self._tmp.name) / "song.wav"
        song.write_bytes(b"fake")
        calls = []
        studio.detect_climax = lambda auto=False: calls.append(auto) or True
        with patch("montage_studio.desktop.filedialog.askopenfilename",
                   return_value=str(song)):
            studio.pick("music", (("音声", "*.wav"),))
        self.assertEqual(calls, [True])
        self.assertEqual(studio.fields["music"].get(), str(song))

    def test_show_climax_updates_main_summary(self):
        studio = self.studio
        studio.fields["music"].set("song.wav")
        analysis = SimpleNamespace(
            bpm=128.0, beats=tuple(i * 0.5 for i in range(40)),
            tempo_map=())
        studio._show_climax(
            ClimaxResult(method="ENERGY_RISE_PLATEAU", drop_time=10.0,
                         climax_start=11.0, climax_end=15.0, reason="ドロップ 10.0秒"),
            [0.2] * 40, analysis=analysis, music="song.wav")
        self.assertIn("BPM 128.0", studio.music_auto_status.get())
        self.assertIn("盛り上がり", studio.music_auto_status.get())
        # Changing the song clears the summary again.
        studio.fields["music"].set("other.wav")
        self.assertIn("変わりました", studio.music_auto_status.get())

    def test_preset_restores_auto_vs_default_distinction(self):
        studio = self.studio
        values = validate_preset_values(
            {"effects_preset": "既定", "effects": {},
             "music_section_auto": False})
        studio._apply_preset_values(values, analyze_music=False)
        self.assertEqual(studio.effects_preset.get(), "既定")
        self.assertFalse(studio.effects_state.is_auto)
        # Detailed UI removed: music section is always auto.
        self.assertTrue(studio.music_section_auto.get())
        values = validate_preset_values(
            {"effects_preset": AUTO_EFFECTS_NAME, "effects": {},
             "music_section_auto": True})
        studio._apply_preset_values(values, analyze_music=False)
        self.assertEqual(studio.effects_preset.get(), AUTO_EFFECTS_NAME)
        self.assertTrue(studio.effects_state.is_auto)
        self.assertTrue(studio.music_section_auto.get())


if __name__ == "__main__":
    unittest.main()
