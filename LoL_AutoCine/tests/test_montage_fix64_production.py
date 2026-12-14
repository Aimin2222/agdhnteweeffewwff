"""fix64 task 3: recording scenes return to the multiangle
(normal) version as a contrast structure -- recording at the
opening / transitions, replay 3D at the climax (kill / finale)
-- while replayonly stays all-3D.

Covers: contrast range planning (exact tiling = match time only
moves forward, no instant shown twice, kill always in 3D),
slice_windows visible-range angle rotation, the explicit
capture_ranges render path with real FFmpeg (recording head /
3D climax picture, recording-only empty ranges, invalid
ranges), and _render_bundle wiring + diagnostics including the
no-recording all-3D fallback and the pre-contrast segment
reuse guard.
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from montage_studio import media, production
from montage_studio.direction import validate_style
from montage_studio.multiangle import (
    contrast_3d_ranges, contrast_source_ranges, slice_windows)
from montage_studio.presentation import build_presentation
from montage_studio.production_render import (
    effect_filter, recording_crop_filter, render_checked)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
CLEAN = {"style": "clean", "grade": 0, "accent": 0}


def shot(n=162, kills=(90,), *, start=0, finale=False,
         source_start=6000, sid="shot-001"):
    return {"shot_id": sid, "output_start": start,
            "output_end": start + n, "source_start": source_start,
            "finale_tail": finale,
            "events": [{"output_frame": start + k, "role": "kill"}
                       for k in kills]}


def assert_tiling(case, rows, n):
    case.assertEqual(rows[0]["start_frame"], 0)
    case.assertEqual(rows[-1]["end_frame"], n)
    for prev, nxt in zip(rows, rows[1:]):
        case.assertEqual(prev["end_frame"], nxt["start_frame"])
        case.assertNotEqual(prev["source"], nxt["source"])


class ContrastRangeTests(unittest.TestCase):
    def test_opening_transition_finale_heads(self):
        first = contrast_source_ranges(shot(), is_first=True)
        self.assertEqual(
            [(r["source"], r["role"], r["start_frame"],
              r["end_frame"]) for r in first],
            [("recording", "opening", 0, 54),
             ("3d", "climax", 54, 162)])
        normal = contrast_source_ranges(shot())
        self.assertEqual(
            [(r["source"], r["role"], r["start_frame"],
              r["end_frame"]) for r in normal],
            [("recording", "transition_in", 0, 42),
             ("3d", "climax", 42, 162)])
        finale = contrast_source_ranges(shot(), is_finale=True)
        self.assertEqual(
            [(r["source"], r["role"], r["start_frame"],
              r["end_frame"]) for r in finale],
            [("recording", "transition_in", 0, 36),
             ("3d", "finale_climax", 36, 162)])

    def test_kill_always_in_3d_with_crossfade_clearance(self):
        for kwargs in ({"is_first": True}, {}, {"is_finale": True}):
            rows = contrast_source_ranges(shot(), **kwargs)
            assert_tiling(self, rows, 162)
            climax = [r for r in rows if r["source"] == "3d"]
            self.assertEqual(len(climax), 1)
            # 3D starts >=0.6s before the kill: the 0.30s
            # crossfade centred on the boundary ends >=0.45s
            # before it, so the kill is fully 3D.
            self.assertLessEqual(climax[0]["start_frame"], 90 - 36)
            self.assertGreater(climax[0]["end_frame"], 90)

    def test_long_linger_returns_to_recording_except_finale(self):
        rows = contrast_source_ranges(shot(n=300))
        assert_tiling(self, rows, 300)
        self.assertEqual(rows[-1]["source"], "recording")
        self.assertEqual(rows[-1]["role"], "transition_out")
        self.assertEqual(rows[-1]["start_frame"], 90 + 72)
        finale = contrast_source_ranges(
            shot(n=300, finale=True), is_finale=True)
        self.assertEqual(finale[-1]["source"], "3d")
        self.assertEqual(finale[-1]["end_frame"], 300)

    def test_multi_kill_stays_3d_between_kills(self):
        rows = contrast_source_ranges(shot(n=300, kills=(90, 180)))
        assert_tiling(self, rows, 300)
        climax = [r for r in rows if r["source"] == "3d"]
        self.assertEqual(len(climax), 1)
        self.assertLessEqual(climax[0]["start_frame"], 90 - 36)
        self.assertGreaterEqual(climax[0]["end_frame"], 180 + 72)

    def test_early_kill_has_no_blink_recording_head(self):
        rows = contrast_source_ranges(shot(kills=(30,)))
        assert_tiling(self, rows, 162)
        self.assertEqual(rows[0]["source"], "3d")
        self.assertEqual(rows[0]["start_frame"], 0)

    def test_no_event_shot_is_recording(self):
        rows = contrast_source_ranges(shot(kills=()))
        self.assertEqual(
            [(r["source"], r["role"]) for r in rows],
            [("recording", "recording_no_climax")])
        self.assertEqual(contrast_3d_ranges(shot(kills=())), [])

    def test_no_recording_fallback_is_all_3d(self):
        rows = contrast_source_ranges(
            shot(), recording_available=False)
        self.assertEqual(
            [(r["source"], r["role"], r["start_frame"],
              r["end_frame"]) for r in rows],
            [("3d", "all_3d_no_recording", 0, 162)])

    def test_3d_ranges_shape(self):
        self.assertEqual(contrast_3d_ranges(shot()), [(42, 162)])


class SliceWindowsVisibleTests(unittest.TestCase):
    def test_extra_angles_only_inside_visible_climax(self):
        # Standard shot: recording 0-0.7s, 3D 0.7-2.7s, kill
        # at 1.5s (protected 0.9-2.1s).  The visible pre-kill
        # gap (0.7-0.9s) is too short for an extra-angle blink
        # and stays normal; the post-kill visible gap rotates.
        windows = slice_windows(2.7, [1.5], 4,
                                visible_ranges=[(0.7, 2.7)])
        self.assertEqual(windows[0]["start"], 0.0)
        self.assertEqual(windows[-1]["end"], 2.7)
        for prev, nxt in zip(windows, windows[1:]):
            self.assertEqual(prev["end"], nxt["start"])
        for w in windows:
            if w["angle"] != 0:
                self.assertGreaterEqual(w["start"], 0.7)
                self.assertGreaterEqual(
                    w["end"] - w["start"], 0.45 - 1e-9)
        self.assertTrue(any(w["angle"] != 0 for w in windows))

    def test_default_rotation_unchanged_without_visible(self):
        windows = slice_windows(2.7, [1.5], 4)
        self.assertEqual(windows[0]["angle"], 1)
        self.assertEqual(windows[-1]["end"], 2.7)


class ProductionHelperTests(unittest.TestCase):
    def test_planned_ranges_carry_match_frames(self):
        rows = production._planned_source_ranges(
            shot(), kind="multiangle", is_first=False,
            is_finale=False, recording_available=True)
        self.assertEqual(
            [(r["source"], r["match_start_frame"],
              r["match_end_frame"]) for r in rows],
            [("recording", 6000, 6042), ("3d", 6042, 6162)])
        # Match time advances across the switch: no repeat.
        self.assertEqual(rows[0]["match_end_frame"],
                         rows[1]["match_start_frame"])

    def test_recording_source_availability(self):
        with tempfile.TemporaryDirectory() as td:
            rec = Path(td) / "rec.mp4"
            rec.write_bytes(b"x")
            project = {"recording": str(rec)}
            self.assertEqual(
                production._recording_source(project, shot()),
                (str(rec), True, ""))
            self.assertEqual(
                production._recording_source(
                    {"recording": str(Path(td) / "gone.mp4")},
                    shot())[1:],
                (False, "recording_file_missing"))
            self.assertEqual(
                production._recording_source({}, shot())[1:],
                (False, "no_recording_material"))
            self.assertEqual(
                production._recording_source(
                    {"recording": str(rec),
                     "input_mode": "replay_only"}, shot())[1:],
                (False, "replay_only_input_no_recording"))

    def test_recording_keeps_original_framing(self):
        # fix59 D5 rule kept: no crop/enlarge on the recording
        # branch of the contrast structure either.
        self.assertEqual(
            recording_crop_filter(shot(), (1920, 1080)), "")


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg required")
class ContrastRenderTests(unittest.TestCase):
    """Real FFmpeg: red recording head, blue 3D climax."""

    @classmethod
    def setUpClass(cls):
        cls._td = tempfile.TemporaryDirectory()
        cls.root = Path(cls._td.name)
        cls.recording = cls._make(cls.root / "rec.mp4", "red")
        cls.capture = cls._make(cls.root / "cap.mp4", "blue")

    @classmethod
    def tearDownClass(cls):
        cls._td.cleanup()

    @staticmethod
    def _make(path, color):
        subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-nostdin",
             "-f", "lavfi", "-i",
             f"color={color}:size=640x360:rate=60:duration=5",
             "-f", "lavfi", "-i",
             "sine=frequency=440:sample_rate=48000:duration=5",
             "-c:v", "libx264", "-pix_fmt", "yuv420p",
             "-c:a", "aac", "-shortest", str(path)],
            check=True)
        return path

    def _frame_mean(self, path, frame):
        proc = subprocess.run(
            [FFMPEG, "-hide_banner", "-v", "error", "-nostdin",
             "-i", str(path), "-vf",
             f"select='eq(n\\,{frame})',scale=16:9",
             "-frames:v", "1", "-f", "rawvideo",
             "-pix_fmt", "rgb24", "-"],
            check=True, stdout=subprocess.PIPE)
        data = proc.stdout
        self.assertGreaterEqual(len(data), 16 * 9 * 3)
        px = len(data) // 3
        return tuple(sum(data[i::3]) / px for i in range(3))

    def _render(self, name, ranges):
        return render_checked(
            str(self.recording), shot(source_start=60), self.root,
            name, FFMPEG, FFPROBE, CLEAN,
            capture=str(self.capture), draft=True,
            encoder_policy="cpu", capture_ranges=ranges)

    def test_recording_head_then_3d_climax_picture(self):
        row = self._render("contrast.mov", [(42, 162)])
        self.assertEqual(row["capture_ranges"], [[42, 162]])
        self.assertFalse(row["video_from_capture"])
        out = self.root / "contrast.mov"
        r, g, b = self._frame_mean(out, 10)     # recording head
        self.assertGreater(r, b + 40)
        r, g, b = self._frame_mean(out, 90)     # kill: 3D
        self.assertGreater(b, r + 40)
        r, g, b = self._frame_mean(out, 150)    # linger: 3D
        self.assertGreater(b, r + 40)

    def test_empty_ranges_render_recording_only(self):
        row = self._render("rec_only.mov", [])
        self.assertEqual(row["capture_ranges"], [])
        r, g, b = self._frame_mean(self.root / "rec_only.mov", 90)
        self.assertGreater(r, b + 40)

    def test_invalid_ranges_fail_loudly(self):
        for bad in ([(100, 50)], [(-1, 10)], [(0, 999)],
                    [(0, 100), (50, 120)], [("a", 10)]):
            with self.subTest(bad=bad), \
                    self.assertRaises(media.MediaError):
                self._render("bad.mov", bad)


class RenderBundleWiringTests(unittest.TestCase):
    """_render_bundle multiangle branch with the FFmpeg layer
    faked: wiring, diagnostics, fallback, reuse guard."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.recording = self.root / "rec.mp4"
        self.recording.write_bytes(b"rec")
        self.shots = [shot(sid="shot-001"),
                      shot(start=162, sid="shot-002")]
        self.captures = {
            s["shot_id"]: {
                "video": s["shot_id"] + "-capture.mp4",
                "audio": s["shot_id"] + "-capture.wav",
                "qa": {"multiangle": {
                    "base": production.MULTIANGLE_CONTRAST_BASE}}}
            for s in self.shots}
        self.calls = []

    def tearDown(self):
        self._td.cleanup()

    def _fake_render_checked(self, source, shot_, root, filename,
                             *args, **kwargs):
        self.calls.append({"source": source, "shot": shot_,
                           "kwargs": kwargs})
        (Path(root) / filename).write_bytes(b"segment")
        return {"qa": {"freeze_candidate": False},
                "automatic_repair": False, "encoder": "libx264",
                "encoder_profile": None,
                "video_from_capture": bool(
                    kwargs.get("video_from_capture")),
                "capture_ranges": kwargs.get("capture_ranges")}

    def _run(self, project, parent=None, parent_root=None):
        plan = {"shots": self.shots, "duration_frames": 324}
        styles = {s["shot_id"]: dict(CLEAN) for s in self.shots}
        candidate = self.root / "candidate.mp4"
        candidate.write_bytes(b"c")
        with patch.object(production, "_plan_check",
                          return_value=self.shots), \
                patch.object(production, "_verify_capture_entries",
                             lambda *a: None), \
                patch.object(production, "ensure_disk_space",
                             lambda *a: None), \
                patch.object(production, "resolve_encoder",
                             lambda *a: ("libx264", None)), \
                patch.object(production, "render_checked",
                             side_effect=self._fake_render_checked), \
                patch.object(production, "assemble",
                             return_value=(candidate, {})), \
                patch.object(production, "_final_frame_flicker",
                             return_value={"seconds": 0.0}):
            return production._render_bundle(
                self.root, project, plan, styles, self.captures,
                {}, {}, FFMPEG or "ffmpeg", FFPROBE or "ffprobe",
                0.0, None, lambda s: None, parent=parent,
                parent_root=parent_root,
                changed=set() if parent else None)

    def test_contrast_wiring_and_diagnostics(self):
        rows, _candidate, qa = self._run(
            {"recording": str(self.recording), "music": "m",
             "encoder_policy": "cpu"})
        self.assertEqual(len(self.calls), 2)
        # First shot: 0.9s recording opening; second (finale):
        # 0.6s transition, then 3D to the end.
        self.assertEqual(self.calls[0]["kwargs"]["capture_ranges"],
                         [(54, 162)])
        self.assertEqual(self.calls[1]["kwargs"]["capture_ranges"],
                         [(36, 162)])
        for call in self.calls:
            self.assertEqual(call["source"], str(self.recording))
            self.assertFalse(call["kwargs"].get(
                "video_from_capture"))
        self.assertEqual(rows[0]["source_ranges"][0]["source"],
                         "recording")
        self.assertEqual(rows[0]["source_ranges"][0]["role"],
                         "opening")
        self.assertEqual(rows[0]["cutaway_ranges"], [[54, 162]])
        self.assertEqual(rows[1]["cutaway_ranges"], [[36, 162]])
        self.assertEqual(qa["multiangle_base"],
                         production.MULTIANGLE_CONTRAST_BASE)
        self.assertEqual(qa["multiangle_recording_shots"],
                         ["shot-001", "shot-002"])
        self.assertEqual(qa["multiangle_all_3d_fallback_shots"],
                         [])
        self.assertEqual(
            qa["shot_source_ranges"]["shot-001"],
            rows[0]["source_ranges"])

    def test_no_recording_falls_back_to_all_3d_recorded(self):
        rows, _candidate, qa = self._run(
            {"music": "m", "encoder_policy": "cpu",
             "input_mode": "replay_only"})
        for call in self.calls:
            self.assertIsNone(call["source"])
            self.assertIn("capture_audio", call["kwargs"])
        for row in rows:
            self.assertEqual(row["multiangle_structure"],
                             "all_3d_fallback")
            self.assertEqual(row["multiangle_fallback_reason"],
                             "replay_only_input_no_recording")
            self.assertEqual(
                [(r["source"], r["role"])
                 for r in row["source_ranges"]],
                [("3d", "all_3d_no_recording")])
            self.assertEqual(row["cutaway_ranges"], [])
        self.assertEqual(qa["multiangle_all_3d_fallback_shots"],
                         ["shot-001", "shot-002"])
        self.assertEqual(
            qa["multiangle_fallback_reasons"]["shot-001"],
            "replay_only_input_no_recording")

    def test_pre_contrast_segment_not_reused(self):
        parent_root = self.root / "parent"
        parent_root.mkdir()
        segments = []
        for i, s in enumerate(self.shots):
            name = f"segment-{i:04d}.mov"
            (parent_root / name).write_bytes(b"old")
            segments.append({
                "shot_id": s["shot_id"], "filename": name,
                "cache_key": production._key(
                    s, validate_style(CLEAN),
                    self.captures[s["shot_id"]], {}, {}),
                "encoder": "libx264", "aspect": "16:9",
                "file": production._file_info(parent_root / name),
                # No source_ranges: a pre-fix64 all-3D segment.
            })
        rows, _candidate, _qa = self._run(
            {"recording": str(self.recording), "music": "m",
             "encoder_policy": "cpu"},
            parent={"segments": segments},
            parent_root=parent_root)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(all(not r["reused"] for r in rows))


class ImpactIntegrationTests(unittest.TestCase):
    """fix64: presentation impact fragments spliced into
    effect_filter at the specified insertion points."""

    def _shot(self, finale=False):
        return {"shot_id": "shot-001", "output_start": 0,
                "output_end": 216, "source_start": 0,
                "anchor_output": 90, "finale_tail": finale,
                "events": [{"output_frame": 90, "role": "kill"}]}

    def _style(self, shot, impact=True):
        pres = build_presentation(
            shot, {"tier": "hot", "energy": 0.95, "index": 1,
                   "bpm": 140.0})
        if not impact:
            pres.pop("impact", None)
        return {"style": "impact", "grade": 0.5, "accent": 0.8,
                "presentation": pres}

    def test_impact_fragments_inserted_and_replace_old_pulses(self):
        shot = self._shot()
        vf = effect_filter(self._style(shot), shot,
                           size=(1920, 1080))
        self.assertIn("eq=saturation='1+0.3400*(", vf)
        self.assertNotIn("max(0,1-abs(t-", vf)
        self.assertIn("tmix=frames=2", vf)
        self.assertLess(vf.index("eq=saturation='1+0.3400*("),
                        vf.index("split[glowbase]"))
        self.assertIn("scale=w='1920*(1+0.0550*(", vf)
        self.assertNotIn("exp(-pow", vf)
        self.assertEqual(vf.count("scale=w='1920*(1+"), 1)
        self.assertIn(
            "eq=brightness='0.0850*(1.000*(0.5+0.5*cos(PI*clip(",
            vf)
        self.assertNotIn("*exp(-(t-", vf)
        self.assertIn("vignette=angle='0.2600*(", vf)
        self.assertLess(vf.index("blend=all_mode=screen"),
                        vf.index("vignette=angle='0.2600*("))

    def test_vignette_before_finale_fade(self):
        shot = self._shot(finale=True)
        vf = effect_filter(self._style(shot), shot,
                           size=(1920, 1080))
        self.assertLess(vf.index("vignette=angle='0.2600*("),
                        vf.index("-0.12*clip((t-"))

    def test_old_plan_without_impact_keeps_old_chain(self):
        shot = self._shot()
        vf = effect_filter(self._style(shot, impact=False), shot,
                           size=(1920, 1080))
        self.assertIn("max(0,1-abs(t-", vf)
        self.assertIn("exp(-pow", vf)
        self.assertIn("*exp(-(t-", vf)
        self.assertNotIn("cos(PI*clip(", vf)
        self.assertNotIn("vignette=angle='", vf)


class AaWiringTests(unittest.TestCase):
    def _shot(self, windows):
        return {"shot_id": "shot-001", "output_start": 600,
                "output_end": 816, "source_start": 0,
                "events": [{"id": 7, "output_frame": 690,
                            "role": "kill"}],
                "aa_windows": windows}

    def test_detected_window_converts_to_local_seconds(self):
        shot = self._shot([{
            "detected": True, "event_id": 7,
            "start_s": 99.0, "end_s": 100.0,
            "output_start_frame": 630,
            "output_end_frame": 690}])
        self.assertEqual(production._aa_intervals_for_shot(shot),
                         [[0.5, 1.5]])
        production._annotate_aa_intervals({"shots": [shot]})
        self.assertEqual(shot["aa_intervals"], [[0.5, 1.5]])
        pres = build_presentation(
            shot, {"tier": "hot", "energy": 0.95, "index": 1,
                   "bpm": 140.0})
        self.assertTrue(pres["impact"]["aa_moments"])

    def test_fallback_window_not_an_aa_interval(self):
        shot = self._shot([{
            "detected": False, "event_id": 7,
            "output_start_frame": 618,
            "output_end_frame": 690}])
        self.assertEqual(production._aa_intervals_for_shot(shot),
                         [])

    def test_match_clock_only_window_anchors_on_kill(self):
        shot = self._shot([{
            "detected": True, "event_id": 7,
            "start_s": 99.2, "end_s": 100.0}])
        self.assertEqual(production._aa_intervals_for_shot(shot),
                         [[0.7, 1.5]])

    def test_old_plan_without_aa_data_untouched(self):
        shot = {"shot_id": "shot-001", "output_start": 0,
                "output_end": 216, "events": []}
        self.assertIsNone(production._aa_intervals_for_shot(shot))
        production._annotate_aa_intervals({"shots": [shot]})
        self.assertNotIn("aa_intervals", shot)

    def test_hitstop_candidates_recorded_local_not_rendered(self):
        shot = self._shot([])
        shot["hitstop_candidates"] = [
            {"kind": "aa_hit", "output_frame": 660,
             "duration_s": 0.035, "strength": 1.0,
             "beat_diff_ms": 12.5},
            {"kind": "kill", "output_frame": 690,
             "duration_s": 0.07, "strength": 1.0,
             "beat_diff_ms": None}]
        rows = production._hitstop_local(shot)
        self.assertEqual([r["local_seconds"] for r in rows],
                         [1.0, 1.5])
        self.assertTrue(all(r["rendered"] is False for r in rows))


if __name__ == "__main__":
    unittest.main()
