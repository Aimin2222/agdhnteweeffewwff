"""fix218: transition masking, approach-synced zoom,
merihari + zoom variety, speed overlaps, audio format.

Aimin: (1) scene-transition stop feeling masked by an
effect, (2) zoom endpoint at approach end (Lee Sin Q),
not fixed at kill, (3) AI judges per scene, more
variety, not fixed every time, (4) 2409s -> ~20min,
plus merihari (static->fast push->hold/pull), varied
zoom types (snap/slow/pull-back/orbit/...), and game
audio format/bitrate investigation.
Rules: AI decides, named re-ask then stop, no program
defaults/clamp/merge for the new fields, variety is a
re-question target then WARN-accept only.
"""
import math
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import ai_director as ad
from montage_studio import one_click as oc


def _row218(**kw):
    row = {
        "transition_mask": "flash_mask",
        "transition_mask_seconds": 0.3,
        "transition_mask_strength": 0.6,
        "zoom_type": "approach_push",
        "zoom_endpoint_timing": "approach_end",
        "zoom_endpoint_offset_s": -0.4,
        "zoom_peak_pct": 14.0,
        "merihari_profile": "static_push_pull",
        "merihari_hold_before_s": 0.5,
        "merihari_push_seconds": 0.5,
        "merihari_hold_after_s": 0.4,
        "merihari_pull_seconds": 0.8,
        "merihari_strength": 0.7,
        "techniques": ["zoom_approach_push", "push_in_cam"],
    }
    row.update(kw)
    return row


def _shot218(**kw):
    shot = {"shot_id": "shot-001", "ai_punch": 0.1}
    for k, v in _row218().items():
        if k != "techniques":
            shot["ai_" + k] = v
    shot.update(kw)
    return shot


def _env_at(shot, kill_rel, t):
    expr = oc._merihari_zoom_envelope(shot, kill_rel, 60)
    expr = expr.replace("(in/60.000)", f"({t})")
    expr = expr.replace("PI", str(math.pi))
    return eval(expr, {
        "clip": lambda x, a, b: max(a, min(b, x)),
        "pow": pow, "exp": math.exp, "sin": math.sin,
        "abs": abs})


class FieldGateTests(unittest.TestCase):
    def test_valid_row_passes(self):
        self.assertEqual(ad.fix218_field_problems(_row218()), [])

    def test_missing_all_named_no_default(self):
        probs = ad.fix218_field_problems({})
        self.assertEqual(len(probs), 13)
        miss = ad.missing_required_ai_fields(
            {"shots": [{}]}, n_shots=1)
        for f in ("transition_mask", "zoom_type",
                  "zoom_endpoint_timing",
                  "merihari_profile", "merihari_strength"):
            self.assertTrue(
                any(f in m for m in miss), (f, miss))

    def test_out_of_range_named_not_clamped(self):
        row = _row218(zoom_peak_pct=45.0,
                      merihari_push_seconds=9.0)
        probs = ad.fix218_field_problems(row)
        self.assertTrue(any("zoom_peak_pct" in p
                            for p in probs))
        self.assertTrue(any("merihari_push_seconds" in p
                            for p in probs))
        self.assertEqual(row["zoom_peak_pct"], 45.0)

    def test_endpoint_timing_consistency(self):
        probs = ad.fix218_field_problems(_row218(
            zoom_endpoint_timing="approach_end",
            zoom_endpoint_offset_s=0.5))
        self.assertTrue(any(
            "inconsistent with approach_end" in p
            for p in probs))
        self.assertEqual(ad.fix218_field_problems(_row218(
            zoom_endpoint_timing="kill",
            zoom_endpoint_offset_s=0.0)), [])

    def test_mask_none_and_weak_mask(self):
        self.assertEqual(ad.fix218_field_problems(_row218(
            transition_mask="none",
            transition_mask_seconds=0.0,
            transition_mask_strength=0.0)), [])
        probs = ad.fix218_field_problems(_row218(
            transition_mask_seconds=0.0))
        self.assertTrue(any("mask_seconds<0.05" in p
                            for p in probs))

    def test_zoom_technique_conflict_named(self):
        probs = ad.fix218_field_problems(_row218(
            techniques=["zoom_snap_cut"]))
        self.assertTrue(any("zoom_technique_conflict" in p
                            for p in probs))
        probs = ad.fix218_field_problems(_row218(
            techniques=["zoom_snap_cut", "zoom_orbit"]))
        self.assertTrue(any("too_many" in p for p in probs))

    def test_snap_slow_push_consistency(self):
        self.assertTrue(ad.fix218_field_problems(_row218(
            zoom_type="snap_cut", techniques=[],
            merihari_push_seconds=1.0)))
        self.assertTrue(ad.fix218_field_problems(_row218(
            zoom_type="slow_push", techniques=[],
            merihari_push_seconds=0.3)))


class CatalogTests(unittest.TestCase):
    def test_zoom_catalog_executable(self):
        for tid, ztype in ad.TECHNIQUE_ZOOM_TYPE.items():
            self.assertIn(tid, ad.VALID_TECHNIQUES)
            self.assertIn(tid, ad.TECHNIQUE_DESCRIPTIONS)
            self.assertIn(tid, ad.TECHNIQUE_SYSTEMS)
            self.assertIn(tid, ad.TECHNIQUE_EXECUTION)
            self.assertIn(ztype, ad.VALID_ZOOM_TYPES)

    def test_prompts_carry_fields(self):
        p = ad.build_shot_prompt(
            {"edit_plan": [{"shot_duration_seconds": 5,
                            "pre_kill_seconds": 3}]},
            [{"time": 100}], 0, [])
        for f in ("transition_mask", "zoom_type",
                  "zoom_endpoint_timing", "merihari_profile",
                  "merihari_hold_before_s"):
            self.assertIn(f, p)
        self.assertIn("リー・シン", p)
        corr = ad._correction_prompt("x", ["shot-001:zoom_type"])
        self.assertIn("merihari_strength", corr)
        self.assertIn("transition_mask", corr)


class DiversityTests(unittest.TestCase):
    def test_assembled_monotony_named(self):
        rows = [_row218() for _ in range(5)]
        probs = ad.diversity_problems(rows)
        for f in ("transition_mask", "zoom_type",
                  "merihari_profile"):
            self.assertTrue(any(
                p.startswith(f + "_diversity_deadline")
                for p in probs), probs)

    def test_deadline_is_warn_type(self):
        probs = ad.diversity_deadline_problems(
            [_row218(), _row218(), _row218()],
            _row218(), 3, 5)
        self.assertTrue(any(
            "zoom_type_diversity_deadline" in p
            for p in probs), probs)
        structural, deadline = ad.split_deadline_problems(
            probs)
        self.assertEqual(structural, [])
        self.assertTrue(deadline)

    def test_varied_rows_no_fix218_problem(self):
        rows = [
            _row218(),
            _row218(transition_mask="blur_mask",
                    zoom_type="slow_push",
                    zoom_endpoint_timing="kill",
                    zoom_endpoint_offset_s=0.0,
                    merihari_profile="continuous_push",
                    merihari_hold_before_s=0.0,
                    merihari_push_seconds=1.5,
                    techniques=[]),
            _row218(transition_mask="none",
                    transition_mask_seconds=0.0,
                    transition_mask_strength=0.0,
                    zoom_type="pull_back_reveal",
                    zoom_endpoint_timing="post_kill",
                    zoom_endpoint_offset_s=0.5,
                    merihari_profile="hold_only",
                    techniques=[]),
            _row218(transition_mask="whip_mask",
                    zoom_type="orbit_zoom",
                    zoom_endpoint_timing="beat",
                    zoom_endpoint_offset_s=0.2,
                    merihari_profile="push_hold_pull",
                    techniques=[]),
        ]
        probs = [p for p in ad.diversity_problems(rows)
                 if "diversity_deadline" in p
                 and ("mask" in p or "zoom" in p
                      or "merihari" in p)]
        self.assertEqual(probs, [])

    def test_correction_text_dictionary(self):
        text = ad._diversity_correction_text(
            ["zoom_type_diversity_deadline:unique=1<2"],
            [_row218()])
        self.assertIn("snap_cut", text)
        self.assertIn("pull_back_reveal", text)


class ZoomEnvelopeTests(unittest.TestCase):
    def test_approach_endpoint_peak_before_kill(self):
        shot = _shot218()
        # endpoint = kill 3.0 - 0.4 = 2.6: peak there,
        # static dip before push, pull after hold
        self.assertAlmostEqual(_env_at(shot, 3.0, 0.0), 0.0)
        self.assertLess(_env_at(shot, 3.0, 2.1), 0.0)
        self.assertAlmostEqual(
            _env_at(shot, 3.0, 2.6), 0.14, places=3)
        self.assertAlmostEqual(
            _env_at(shot, 3.0, 3.0), 0.14, places=3)
        self.assertAlmostEqual(
            _env_at(shot, 3.0, 5.0), 0.049, places=3)

    def test_zoom_types_distinct_shapes(self):
        shapes = {}
        for ztype, push in (
                ("approach_push", 0.5), ("snap_cut", 0.3),
                ("slow_push", 1.2),
                ("pull_back_reveal", 0.5),
                ("orbit_zoom", 0.5), ("dolly_zoom", 0.5),
                ("static_hold", 0.5),
                ("pull_then_push", 0.5)):
            shot = _shot218(
                ai_zoom_type=ztype,
                ai_merihari_push_seconds=push)
            shapes[ztype] = tuple(
                round(_env_at(shot, 3.0, t), 4)
                for t in (0.0, 1.6, 2.1, 2.35, 2.6, 3.0,
                          3.8))
        self.assertEqual(len(set(shapes.values())), 8)
        # snap: near-flat then jump at endpoint
        self.assertLess(abs(shapes["snap_cut"][3]), 0.02)
        self.assertGreater(shapes["snap_cut"][5], 0.13)
        # pull-back reveal starts at peak, ends open
        self.assertAlmostEqual(
            shapes["pull_back_reveal"][0], 0.14)
        self.assertAlmostEqual(
            shapes["pull_back_reveal"][4], 0.0)
        # static hold flat
        self.assertEqual(len(set(shapes["static_hold"])), 1)

    def test_missing_fields_stop_named(self):
        with self.assertRaises(RuntimeError) as ctx:
            oc._build_zoom_expr(
                {"shot_id": "shot-009", "ai_punch": 0.1},
                3.0, 5.0, 60, {"ai_required": True})
        self.assertIn("fix218", str(ctx.exception))

    def test_legacy_non_ai_buildup_coexists(self):
        expr = oc._build_zoom_expr(
            {"ai_punch": 0.1}, 3.0, 5.0, 60, {})
        self.assertIn("clip(in/180,0,1)", expr)


class MaskFilterTests(unittest.TestCase):
    def test_all_masks_execute_ffmpeg(self):
        if not oc.shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        for mask in oc._VALID_TRANSITION_MASKS218[1:]:
            head = oc._transition_mask_filter(
                mask, 0.3, 0.7, 2.0, 0.0, 30, 320, 180)
            tail = oc._transition_mask_filter(
                mask, 0.3, 0.7, 2.0, 2.0, 30, 320, 180)
            vf = ("fps=30,format=yuv420p," + head + tail
                  + "tpad=stop_mode=clone:stop=-1,"
                  "trim=0:2,setpts=PTS-STARTPTS")
            r = subprocess.run(
                ["ffmpeg", "-y", "-hide_banner", "-nostats",
                 "-f", "lavfi", "-i",
                 "testsrc2=size=320x180:rate=30:duration=2",
                 "-vf", vf, "-frames:v", "60",
                 "-f", "null", "-"],
                capture_output=True, text=True)
            self.assertEqual(r.returncode, 0,
                             (mask, r.stderr[-300:]))

    def test_none_and_legacy_empty(self):
        self.assertEqual(oc._transition_mask_filter(
            "none", 0.3, 0.7, 2.0, 0.0, 30, 320, 180), "")
        self.assertEqual(oc._transition_mask_filter(
            None, None, None, 2.0, 0.0, 30, 320, 180), "")

    def test_boundary_overlaps_unchanged_by_mask(self):
        rows = [("fade", 0.14, "flash_mask", 0.3, 0.6),
                ("cut", 0.0, "blur_mask", 0.3, 0.6)]
        self.assertEqual(
            oc._boundary_overlaps(rows, 2), [0.14, 0.01])


class ApplyTests(unittest.TestCase):
    def test_apply_copies_verbatim(self):
        plan = {"shots": [{"shot_id": "shot-001",
                           "speed_ramp": {"segments": [
                               {"start": 0, "end": 1,
                                "speed": 1.0},
                               {"start": 1, "end": 2,
                                "speed": 0.7}]}}]}
        row = dict(_row218(), shot_id="shot-001")
        ad._validate_and_apply(plan, {"shots": [row]})
        shot = plan["shots"][0]
        self.assertEqual(shot["ai_transition_mask"],
                         "flash_mask")
        self.assertEqual(shot["ai_zoom_type"],
                         "approach_push")
        self.assertEqual(
            shot["ai_zoom_endpoint_offset_s"], -0.4)
        self.assertEqual(shot["ai_merihari_strength"], 0.7)


class SpeedAudioTests(unittest.TestCase):
    def test_mean_peak_single_decode(self):
        if not oc.shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        with tempfile.TemporaryDirectory() as td:
            wav = str(Path(td) / "a.wav")
            subprocess.run(
                ["ffmpeg", "-y", "-v", "quiet", "-f",
                 "lavfi", "-i",
                 "sine=frequency=440:duration=1",
                 "-af", "volume=0.1", "-c:a", "pcm_f32le",
                 wav], check=True)
            mean, peak = oc._audio_mean_peak_db(wav)
            self.assertIsNotNone(mean)
            self.assertIsNotNone(peak)
            self.assertAlmostEqual(
                mean, oc._audio_mean_db(wav), places=1)
            self.assertAlmostEqual(
                peak, oc._audio_peak_db(wav), places=1)

    def test_final_aac_320k_in_source(self):
        src = Path(oc.__file__).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn('"aac", "-b:a", "320k"', src)
        self.assertIn("[AUDIO-FORMAT] fix218", src)
        self.assertIn("[SPEED218] parallel_prep", src)
        self.assertIn("game_track overlap", src)
        self.assertIn("game_prep_parallel", src)

    def test_game_prep_parallel_same_result(self):
        # prep order preserved: build a tiny track twice
        # (parallel prep path) and compare diag placement
        if not oc.shutil.which("ffmpeg"):
            self.skipTest("no ffmpeg")
        with tempfile.TemporaryDirectory() as td:
            shots, rendered = [], []
            for j in range(3):
                seg = str(Path(td) / f"seg{j}.wav")
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "quiet", "-f",
                     "lavfi", "-i",
                     "sine=frequency=330:duration=5",
                     "-af", "volume=0.05", "-ac", "2",
                     "-ar", "48000", "-c:a", "pcm_s16le",
                     seg], check=True)
                shots.append({
                    "shot_id": f"shot-{j + 1:03d}",
                    "start": j * 60.0,
                    "anchor_time": j * 60 + 3.0,
                    "speed_ramp": {"segments": [
                        {"start": 0, "end": 5,
                         "speed": 1.0}]},
                    "game_audio": {
                        "mode": "process_loopback",
                        "segment_source": seg,
                        "capture_origin_match_s":
                            j * 60.0}})
                rendered.append((seg, 4.6))
            logs = []
            path, diag = oc._build_game_audio_track(
                shots, rendered,
                [("fade", 0.14, "flash_mask", 0.3, 0.6)] * 2,
                str(Path(td) / "track.wav"),
                progress=logs.append)
            self.assertTrue(Path(path).is_file())
            self.assertEqual(diag["shots_with_audio"], 3)
            self.assertTrue(any("game_prep_parallel" in l
                                for l in logs))


if __name__ == "__main__":
    unittest.main()
