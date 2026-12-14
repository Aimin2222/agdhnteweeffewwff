"""Presentation vocabulary tests (rebuilt 2026-12-12).

Covers the lolnam/janetto-style vocabulary:
- speed ramp breakpoints (kill/endpoints fixed, one smooth hill)
- one unified grade (no hue cycling) + haze/glow, section-boundary
  beat zoom (no shake), small bottom-left callout, short
  fade/dissolve transitions only, music duck/stop (no kill SFX),
  fix44 one-main-accent selection (finale two, rest pruned),
  energy structure
- real synthetic render: segment with speed warp + grade + beat
  motion + callout, and assemble() with ducking mix
Synthetic media only; no real player names.
"""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from montage_studio.auto_judgment import build_auto_judgment, styles_for_plan
from montage_studio.direction import validate_style
from montage_studio.planner import PlanError
from montage_studio.presentation import (
    GRADE_PALETTES, PRESENTATION_INTENSITY, speed_breakpoints,
    validate_presentation)
from montage_studio.production_render import (
    CUTAWAY_CROSSFADE_SECONDS, _music_presentation, assemble,
    effect_filter, render_segment)

BASE_STYLE = {"style": "cinematic", "grade": 0.55, "accent": 0.45}  # fix63
FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")


def _shot(index, start, length=216, kill_at=120, roles=("kill",)):
    events = [{"id": str(index * 10 + j + 1), "role": role,
               "match_time": float(index * 10 + j),
               "source_frame": start + kill_at,
               "output_frame": start + kill_at}
              for j, role in enumerate(roles)]
    return {"shot_id": f"shot-{index + 1:03d}",
            "source_start": start, "source_end": start + length,
            "output_start": start, "output_end": start + length,
            "anchor_event": events[-1]["id"],
            "anchor_output": start + kill_at,
            "events": events, "camera": {"scene_keyframes": []},
            "grade": 0.28, "climax_aligned": index == 2}


def _plan():
    energy = [0.15] * 8 + [0.55] * 8 + [0.95] * 12
    return {"schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
            "duration_frames": 648, "output_mode": "horizontal",
            "shots": [_shot(0, 0), _shot(1, 216),
                      _shot(2, 432, roles=("kill", "kill"))],
            "beat_frames": list(range(0, 648, 26)),
            "music_analysis": {"bpm": 140.0,
                               "tempo_map": [[0.0, 140.0]]},
            "climax_analysis": {"method": "ENERGY_RISE_PLATEAU",
                                "drop_time": 9.0, "climax_start": 9.5,
                                "peak_energy": 0.95, "confidence": 0.9,
                                "used_for_finale": True,
                                "energy": energy},
            "music_section": {"mode": "AUTO", "start": 0.0,
                              "duration": 20.0, "reason": "自動選択"}}


class SpeedRampTests(unittest.TestCase):
    def test_kill_and_endpoints_fixed_one_smooth_hill(self):
        points = speed_breakpoints(216, 120, 1.0)
        self.assertIsNotNone(points)
        self.assertEqual(points[0], [0, 0])
        self.assertEqual(points[-1], [216, 216])
        self.assertIn([120, 120], points)
        slopes = [(points[i + 1][1] - points[i][1])
                  / (points[i + 1][0] - points[i][0])
                  for i in range(len(points) - 1)]
        # Deep slow (2026-12-12): eases down before the kill,
        # minimum ~0.40x just after it, then recovers.  The
        # compensation is spread over the whole shot.
        kill_idx = points.index([120, 120])
        self.assertLessEqual(slopes[kill_idx - 1], 0.7)
        self.assertLess(slopes[kill_idx], 0.7)
        # fix56 landing hit-stop: deepest segment ~0.22x,
        # never a freeze/replay; compensation bounded.
        self.assertLessEqual(min(slopes), 0.34)
        self.assertTrue(all(0.20 <= s <= 1.6 for s in slopes), slopes)
        self.assertLess(min(slopes), slopes[0])
        self.assertLess(min(slopes), slopes[-1])
        # Source consumed equals output on each side (sync kept).
        self.assertEqual(points[kill_idx][1], 120)

    def test_short_shot_and_zero_factor_have_no_ramp(self):
        self.assertIsNone(speed_breakpoints(90, 45, 1.0))
        self.assertIsNone(speed_breakpoints(216, 120, 0.0))
        self.assertIsNone(speed_breakpoints(216, 20, 1.0))


class PresentationBuildTests(unittest.TestCase):
    def test_all_families_present_and_structure_scales(self):
        judgment = build_auto_judgment(_plan())
        rows = judgment["shots"]
        for row in rows:
            pres = row["presentation"]
            self.assertIn("grade", pres)
            self.assertIn("glow", pres)
            self.assertIn("audio_events", pres)
            validate_presentation(pres)
            # Transitions are fade/dissolve only (fix44: short,
            # cut-centred); geometric shapes never auto-appear.
            self.assertIn(pres["transition"]["name"],
                          ("fade", "dissolve"))
            self.assertLessEqual(pres["transition"]["duration"], 0.25)
            # fix44: one main accent per shot (finale two); the
            # selection is recorded and dropped accents are gone.
            sel = pres["selection"]
            self.assertLessEqual(len(sel["chosen"]), sel["budget"])
            # fix59: kill callout abolished; fix50 highlight
            # glow boost and fix63 medium/hot/highlight zoom
            # punch are kept outside the budget, so the finale
            # may record 4 (two main accents + glow + zoom).
            self.assertLessEqual(sel["budget"], 4)
            self.assertNotIn("callout", sel["chosen"])
            self.assertLessEqual(
                len([c for c in sel["chosen"]
                     if c not in ("callout", "glow_boost",
                                   "zoom")]), 2)
        quiet, _medium, hot = (r["presentation"] for r in rows)
        # Music structure: quiet section weaker than the climax.
        self.assertLess(quiet["factor"], hot["factor"])
        # Unified grade: identical on every scene, hue never
        # rotates, saturation pulled down (no per-scene cycling).
        self.assertEqual(quiet["grade"], hot["grade"])
        self.assertEqual(hot["grade"]["hue"], 0.0)
        self.assertAlmostEqual(hot["grade"]["saturation"], 0.84)  # fix56
        # Glow base + bright haze on every shot (constant base
        # look); fix50: on the highlight/finale the skill glow
        # boost is kept outside the budget (skill emphasis).
        self.assertEqual(hot["glow"]["haze"], 0.15)  # fix53 halved
        self.assertGreater(hot["glow"]["base"], 0)
        self.assertIn("glow_boost", hot["selection"]["chosen"])
        self.assertGreater(hot["glow"]["kill_boost"], 0.0)
        # Finale multi-kill: music stop, no kill SFX (removed).
        finale_event = hot["audio_events"][0]
        self.assertTrue(finale_event["stop"])
        self.assertLessEqual(finale_event["depth"], 0.35)
        self.assertEqual(finale_event["sfx_volume"], 0.0)
        # fix63: on medium/hot/highlight shots the zoom punch
        # is base vocabulary kept outside the accent budget,
        # so the finale keeps it alongside slow + music stop.
        # Quiet shots still compete for it; here the retained
        # medium/hot punches exhaust the rationing allowance,
        # so the quiet punch is rationed out (recorded).
        self.assertNotIn("beat_motion", quiet)
        self.assertIn("zoom", quiet["selection"]["dropped"])
        self.assertIn("beat_motion", hot)
        self.assertEqual(hot["beat_motion"]["zoom"], 0.05)
        self.assertNotIn("zoom", hot["selection"]["dropped"])
        # Finale main accents: speed ramp + music duck/stop,
        # plus skill glow boost (fix50) and zoom punch
        # (fix63); no callout (fix59).
        self.assertEqual(hot["selection"]["chosen"],
                         ["slow", "duck", "glow_boost", "zoom"])
        self.assertIn("speed", hot)
        self.assertNotIn("callout", hot)
        # Quiet shot keeps only the fix54 kill flash after
        # rationing removes its zoom punch.
        self.assertEqual(quiet["selection"]["chosen"],
                         ["glow_boost"])
        self.assertNotIn("callout", quiet)
        # Recording <-> 3D cutaway crossfade is 0.30s (fix44:
        # long dissolves read as mosaic double-exposure).
        self.assertAlmostEqual(CUTAWAY_CROSSFADE_SECONDS, 0.20)  # fix66

    def test_grade_is_unified_not_cycled_per_scene(self):
        judgment = build_auto_judgment(_plan())
        grades = [r["presentation"]["grade"]
                  for r in judgment["shots"]]
        self.assertEqual(len(GRADE_PALETTES), 1)
        self.assertEqual([g["name"] for g in grades],
                         ["unified"] * len(grades))
        self.assertTrue(all(g == grades[0] for g in grades))

    def test_styles_carry_presentation_and_callout(self):
        plan = _plan()
        styles, _ = styles_for_plan(plan, BASE_STYLE, effects_auto=True)
        for style in styles.values():
            self.assertIn("presentation", style)
            # fix59: kill callout abolished on every shot.
            chosen = style["presentation"]["selection"]["chosen"]
            self.assertNotIn("callout", chosen)
            self.assertFalse(style.get("callout"))
            validate_style(style)
        self.assertFalse(any(s.get("callout")
                             for s in styles.values()))
        # Manual mode unchanged: no presentation injected.
        manual, _ = styles_for_plan(plan, BASE_STYLE)
        for style in manual.values():
            self.assertNotIn("presentation", style)

    def test_validate_presentation_rejects_bad_values(self):
        with self.assertRaises(PlanError):
            validate_presentation({"grade": {"name": "x", "hue": 99,
                                             "saturation": 1.0,
                                             "contrast": 1.0,
                                             "balance": [0, 0, 0]}})
        with self.assertRaises(PlanError):
            validate_presentation({"unknown": 1})
        with self.assertRaises(PlanError):
            validate_style(dict(BASE_STYLE, presentation={"factor": 9}))

    def test_intensity_single_tuning_point(self):
        self.assertEqual(set(PRESENTATION_INTENSITY),
                         {"speed", "music_duck", "grade", "glow",
                          "callout", "beat_motion", "structure"})

    def test_music_presentation_expression_and_sfx(self):
        plan = _plan()
        plan["auto_judgment"] = build_auto_judgment(plan)
        expr, sfx = _music_presentation(plan)
        self.assertIsNotNone(expr)
        self.assertIn("max(0.7079", expr)        # fix66 duck floor
        self.assertIn("clip((t-", expr)          # smooth envelope
        self.assertEqual(len(sfx), 0)            # kill SFX removed
        manual = _plan()
        self.assertEqual(_music_presentation(manual), (None, []))

    def test_effect_filter_unified_grade_glow_beat_small_callout(self):
        plan = _plan()
        styles, _ = styles_for_plan(plan, BASE_STYLE, effects_auto=True)
        shot = plan["shots"][2]
        vf = effect_filter(styles[shot["shot_id"]], shot,
                           fontfile="/usr/share/fonts/truetype/dejavu/"
                                    "DejaVuSans-Bold.ttf",
                           size=(1920, 1080))
        # Unified grade fragments: saturation down, warm balance,
        # lifted blacks -- and no hue rotation anywhere.
        self.assertNotIn("hue=h=", vf)
        self.assertIn("saturation=0.84", vf)  # fix56
        self.assertIn("colorbalance=", vf)
        self.assertIn("curves=all='0/0.045", vf)  # fix56 lifted blacks
        # Highlight glow (screen blend) + bright haze edges.
        self.assertIn("blend=all_mode=screen", vf)
        self.assertIn("vignette=angle=", vf)
        self.assertIn("mode=backward", vf)
        # fix44 accent budget: the finale's main accents are
        # slow + music stop, so flash/chroma are pruned.
        # fix63: the zoom punch is kept outside the budget on
        # the highlight finale (Gaussian scale, no mod pulse).
        # fix59: no kill callout; fix50: skill glow kept.
        self.assertNotIn("0.120*exp(-25*", vf)   # no flash
        self.assertNotIn("rgbashift", vf)         # no chroma
        self.assertNotIn("mod(t-", vf)
        self.assertIn("1+0.0600*", vf)            # fix64 impact zoom punch
        self.assertNotIn("fontsize=84", vf)       # fix59 kill text abolished
        self.assertNotIn("DOUBLE KILL", vf)
        # fix64: glow pulse is the raised-cosine impact envelope
        self.assertIn("cos(PI*clip((t-", vf)
        # Finale tail: fog fade after the fix56 afterglow
        # (brightness -0.12 max, never true black) at shot end.
        finale = dict(shot, finale_tail=True)
        vf_finale = effect_filter(styles[shot["shot_id"]], finale,
                                  fontfile="/usr/share/fonts/truetype/"
                                           "dejavu/DejaVuSans-Bold.ttf",
                                  size=(1920, 1080))
        self.assertIn("-0.12*clip((t-2.4000)/1.2000,0,1)", vf_finale)
        self.assertNotIn("fade=t=out:s=144:n=72", vf_finale)


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg required")
class SyntheticRenderTests(unittest.TestCase):
    def _make(self, path, seconds=4):
        subprocess.run(
            [FFMPEG, "-y", "-v", "error",
             "-f", "lavfi", "-i",
             f"testsrc2=s=640x360:r=60:d={seconds}",
             "-f", "lavfi", "-i",
             f"sine=frequency=440:d={seconds}",
             "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
             "-c:a", "aac", str(path)], check=True)

    def test_segment_with_speed_warp_and_presentation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.mp4"
            self._make(source)
            plan = _plan()
            styles, _ = styles_for_plan(plan, BASE_STYLE,
                                        effects_auto=True)
            shot = dict(plan["shots"][2])
            shot["source_start"] = 0
            dst = root / "segment-0000.mov"
            render_segment(str(source), shot, dst, FFMPEG,
                           styles[shot["shot_id"]], draft=True)
            probe = subprocess.run(
                [FFPROBE, "-v", "error", "-count_frames",
                 "-select_streams", "v:0", "-show_entries",
                 "stream=nb_read_frames", "-of", "csv=p=0", str(dst)],
                capture_output=True, text=True, check=True)
            self.assertEqual(int(probe.stdout.strip()), 216)

    def test_assemble_with_ducking_and_sfx(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plan = _plan()
            plan["auto_judgment"] = build_auto_judgment(plan)
            styles, _ = styles_for_plan(plan, BASE_STYLE,
                                        effects_auto=True)
            source = root / "source.mp4"
            self._make(source, seconds=5)
            music = root / "music.wav"
            subprocess.run(
                [FFMPEG, "-y", "-v", "error", "-f", "lavfi", "-i",
                 "sine=frequency=220:d=12", "-c:a", "pcm_s16le",
                 str(music)], check=True)
            names = []
            for i, shot in enumerate(plan["shots"]):
                local = dict(shot)
                local["source_start"] = 0
                name = f"segment-{i:04d}.mov"
                render_segment(str(source), local, root / name, FFMPEG,
                               styles[shot["shot_id"]], draft=True)
                names.append(name)
            candidate, qa = assemble(
                root, names, str(music), plan, 0.0, FFMPEG, FFPROBE,
                lambda _msg: None, draft=True)
            self.assertTrue(candidate.exists())
            self.assertAlmostEqual(qa["video_seconds"], 648 / 60,
                                   delta=0.1)
            self.assertAlmostEqual(qa["audio_seconds"], 648 / 60,
                                   delta=0.1)


if __name__ == "__main__":
    unittest.main()
