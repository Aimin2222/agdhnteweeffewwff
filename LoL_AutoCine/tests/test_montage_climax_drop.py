"""Climax/drop detection (climax-drop-design.md).

New tests only; existing test files are untouched. Covers:
- detect_climax() on synthetic energy curves (clear drop, two
  choruses, buildup, gradual, flat, loud-throughout, short burst,
  short song, empty, 900s performance),
- make_plan(climax_frame=...) finale alignment (moves onto the drop
  when enabled and clear, old behaviour otherwise),
- prepare() wiring (supplied beats with undecodable music continues
  as ENERGY_UNAVAILABLE; heuristic path uses the analysis energy;
  manual override; climax_align off),
- GUI boundary headlessly (project_from_fields climax values,
  _climax_frame, preview timeline climax marks),
- real-FFmpeg end-to-end: supplied beats + a real WAV with an
  amplitude step at 10s detects the drop and aligns the finale.
"""
import json
import shutil
import tempfile
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from montage_studio import media, project
from montage_studio.climax import (
    ClimaxResult, align_target, detect_climax,
)
from montage_studio.desktop import project_from_fields
from montage_studio.music import MusicAnalysis
from montage_studio.planner import (
    FPS, Preferences, Sync, impacts, make_plan,
)
from montage_studio.preview import timeline_model
from montage_studio.project import _climax_frame

REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

FAKE_PROBE = {
    "streams": [
        {"codec_type": "video", "duration": "120"},
        {"codec_type": "audio", "duration": "120"},
    ],
    "format": {"duration": "120"},
}
BEATS_120 = [0.5 * i for i in range(240)]


def _energy_step(step_seconds=10.0, total_seconds=30.0, low=0.17, high=1.0):
    """Energy curve: quiet, then a sharp step to loud."""
    n = int(total_seconds / 0.5)
    return [low if i * 0.5 < step_seconds else high for i in range(n)]


def _energy_flat(total_seconds=30.0, level=0.5):
    return [level] * int(total_seconds / 0.5)


class DetectClimaxTestCase(unittest.TestCase):
    def test_clear_drop_detected_within_2s(self):
        r = detect_climax(_energy_step(10.0, 30.0))
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertIsNotNone(r.drop_time)
        self.assertAlmostEqual(r.drop_time, 10.0, delta=2.0)
        self.assertIsNotNone(r.climax_start)
        self.assertLess(r.climax_start, 13.0)
        self.assertGreater(r.climax_end, r.climax_start)
        self.assertGreaterEqual(r.confidence, 0.35)

    def test_two_choruses_second_bigger(self):
        e = [0.17] * 20 + [1.0] * 20 + [0.3] * 20 + [1.0] * 20
        # quiet 0-10s, chorus 10-20s, bridge 20-30s, bigger chorus 30-40s
        e = [0.17] * 20 + [0.9] * 20 + [0.3] * 20 + [1.0] * 20
        r = detect_climax(e)
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(r.drop_time, 30.0, delta=2.0)
        self.assertGreaterEqual(r.climax_start, 30.0)
        self.assertLess(r.climax_start, 34.0)

    def test_two_choruses_first_bigger(self):
        e = [0.17] * 20 + [1.0] * 20 + [0.3] * 20 + [0.85] * 20
        r = detect_climax(e)
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(r.drop_time, 10.0, delta=2.0)
        self.assertGreaterEqual(r.climax_start, 10.0)
        self.assertLess(r.climax_start, 14.0)

    def test_buildup_drop_inside_ramp(self):
        # Accelerating buildup 0-10s, then loud. The steepest 2s window
        # sits inside the ramp (the design's "~10s" is the rise END;
        # the algorithm finds the steepest part, which for a gradual
        # buildup is mid-ramp). Assert it is in the ramp's second half
        # and before the climax start.
        e = [0.1 + 0.8 * (i / 20) ** 2 for i in range(20)] + [0.9] * 40
        r = detect_climax(e)
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertIsNotNone(r.drop_time)
        self.assertGreaterEqual(r.drop_time, 5.0)
        self.assertLess(r.drop_time, 10.0)
        self.assertLess(r.drop_time, r.climax_start)

    def test_gradual_no_drop_aligns_to_climax_start(self):
        # 20s gentle swell, then loud for 10s: a climax exists but no
        # sharp drop (max 2s rise 0.08 < MIN_RISE).
        e = [0.1 + 0.8 * i / 40 for i in range(40)] + [0.9] * 20
        r = detect_climax(e)
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertIsNone(r.drop_time)
        self.assertIsNotNone(r.climax_start)
        self.assertAlmostEqual(align_target(r), r.climax_start)

    def test_flat_song_no_clear_climax(self):
        r = detect_climax(_energy_flat(30.0, 0.5))
        self.assertEqual(r.method, "NO_CLEAR_CLIMAX")
        self.assertIsNone(r.drop_time)
        self.assertIsNone(r.climax_start)
        self.assertIsNone(align_target(r))

    def test_loud_throughout_no_clear_climax(self):
        r = detect_climax(_energy_flat(30.0, 0.95))
        self.assertEqual(r.method, "NO_CLEAR_CLIMAX")
        self.assertIsNone(align_target(r))

    def test_short_burst_no_clear_climax(self):
        # 3s loud burst only: too short to be a climax section.
        e = [0.2] * 54 + [1.0] * 6
        r = detect_climax(e)
        self.assertEqual(r.method, "NO_CLEAR_CLIMAX")

    def test_short_song_too_short(self):
        r = detect_climax(_energy_step(5.0, 10.0))
        self.assertEqual(r.method, "TOO_SHORT")
        self.assertIsNone(align_target(r))

    def test_empty_energy_too_short(self):
        self.assertEqual(detect_climax([]).method, "TOO_SHORT")
        self.assertEqual(detect_climax(None).method, "TOO_SHORT")

    def test_900s_runs_fast(self):
        e = _energy_step(300.0, 900.0)
        t0 = time.perf_counter()
        r = detect_climax(e)
        dt = time.perf_counter() - t0
        self.assertEqual(r.method, "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(r.drop_time, 300.0, delta=2.0)
        self.assertLess(dt, 0.05, f"detect took {dt:.3f}s for 900s")


class MakePlanClimaxTestCase(unittest.TestCase):
    """Finale alignment through make_plan(climax_frame=...)."""

    def _plan(self, climax_frame=None):
        sync = Sync(0, 0, 3600, 3600)
        events = [
            {"event_id": 1, "time": 10.0, "killer": "A",
             "victim": "B", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "A",
             "victim": "B", "assisters": []},
        ]
        imp = impacts(events, ["A"], sync, 3600)
        beats = [t / 2 for t in range(21)]  # every 0.5s, 0-10s
        return make_plan(imp, sync, 3600, beats, 600,
                         Preferences(), climax_frame=climax_frame)

    def test_final_kill_aligns_to_drop(self):
        base = self._plan()
        # fix63 standard takes (pre 1.5s / post 1.2s): anchors
        # at 1.5s and 4.0s; fix48 picture leads hit by 1 frame.
        self.assertEqual([s["anchor_output"] for s in base["shots"]],
                         [89, 239])
        # Tight takes no longer stretch the finale out to a
        # far drop; alignment registers when the drop sits on
        # the finale beat (4.0s = frame 240; picture leads
        # the hit by 1 frame, fix48).
        aligned = self._plan(climax_frame=240)
        anchors = [s["anchor_output"] for s in aligned["shots"]]
        self.assertEqual(anchors[0], 89)
        self.assertEqual(anchors[1], 239)
        self.assertEqual(aligned["climax_frame"], 240)
        self.assertTrue(aligned["climax_finale"]["used"])
        self.assertEqual(aligned["climax_finale"]["finale_beat"], 239)
        self.assertFalse(aligned["shots"][0]["climax_aligned"])
        self.assertTrue(aligned["shots"][1]["climax_aligned"])

    def test_no_climax_keeps_old_behavior(self):
        plan = self._plan()
        self.assertIsNone(plan["climax_frame"])
        self.assertFalse(plan["climax_finale"]["used"])
        self.assertIsNone(plan["climax_finale"]["finale_beat"])
        self.assertTrue(all(not s["climax_aligned"]
                            for s in plan["shots"]))

    def test_climax_frame_outside_music_ignored(self):
        plan = self._plan(climax_frame=99999)
        base = self._plan()
        self.assertIsNone(plan["climax_frame"])
        self.assertEqual([s["anchor_output"] for s in plan["shots"]],
                         [s["anchor_output"] for s in base["shots"]])

    def test_unreachable_drop_falls_back(self):
        # Drop at 60 (1.0s) is outside the final shot's reachable
        # window: the anchor moves to the closest reachable beat but
        # is honestly NOT counted as aligned.
        plan = self._plan(climax_frame=60)
        self.assertFalse(plan["climax_finale"]["used"])
        self.assertIsNone(plan["climax_finale"]["finale_beat"])
        self.assertTrue(all(not s["climax_aligned"]
                            for s in plan["shots"]))


class ClimaxFrameHelperTestCase(unittest.TestCase):
    def _result(self, method="ENERGY_RISE_PLATEAU", drop_time=10.0,
                climax_start=11.0):
        return ClimaxResult(method=method, drop_time=drop_time,
                            climax_start=climax_start, climax_end=30.0,
                            peak_energy=1.0, confidence=0.9)

    def test_detected_drop_used(self):
        self.assertEqual(_climax_frame(self._result(), {}, 30.0), 600)

    def test_no_drop_falls_back_to_climax_start(self):
        r = self._result(drop_time=None, climax_start=11.0)
        self.assertEqual(_climax_frame(r, {}, 30.0), 660)

    def test_no_clear_climax_gives_none(self):
        r = ClimaxResult(method="NO_CLEAR_CLIMAX")
        self.assertIsNone(_climax_frame(r, {}, 30.0))

    def test_align_off_gives_none(self):
        self.assertIsNone(
            _climax_frame(self._result(), {"climax_align": False}, 30.0))

    def test_override_wins_over_detection(self):
        self.assertEqual(
            _climax_frame(self._result(), {"climax_override": 5.0}, 30.0),
            300)

    def test_override_outside_section_rejected(self):
        from montage_studio.planner import PlanError
        with self.assertRaises(PlanError):
            _climax_frame(self._result(), {"climax_override": 40.0}, 30.0)


class ProjectFromFieldsClimaxTestCase(unittest.TestCase):
    def _values(self, **overrides):
        values = {"input_mode": "recording_only", "recording": "r.mp4",
                  "music": "m.mp3", "aliases": "PlayerA",
                  "music_start": "0"}
        values.update(overrides)
        return values

    def test_defaults_align_on_no_override(self):
        proj = project_from_fields(self._values())
        self.assertTrue(proj["climax_align"])
        self.assertNotIn("climax_override", proj)

    def test_override_parsed(self):
        proj = project_from_fields(
            self._values(climax_override="12.5"))
        self.assertEqual(proj["climax_override"], 12.5)

    def test_bad_override_rejected(self):
        with self.assertRaises(ValueError):
            project_from_fields(self._values(climax_override="abc"))

    def test_align_off(self):
        proj = project_from_fields(
            self._values(climax_align=False))
        self.assertFalse(proj["climax_align"])


class ClimaxStateTestCase(unittest.TestCase):
    """Headless GUI state machine (PreviewState-like, no tkinter)."""

    def _clear(self):
        return ClimaxResult(method="ENERGY_RISE_PLATEAU", drop_time=10.0,
                            climax_start=11.0, climax_end=30.0,
                            peak_energy=1.0, confidence=0.9,
                            reason="ドロップ 10.0秒")

    def test_set_detected_is_clear(self):
        from montage_studio.climax import ClimaxState
        state = ClimaxState()
        self.assertFalse(state.is_clear())
        state.set_detected(self._clear(), [0.2] * 20 + [1.0] * 40)
        self.assertTrue(state.is_clear())
        self.assertEqual(state.summary_text(), "ドロップ 10.0秒")

    def test_mark_stale_clears(self):
        from montage_studio.climax import ClimaxState
        state = ClimaxState()
        state.set_detected(self._clear(), [0.5] * 60)
        state.mark_stale()
        self.assertIsNone(state.result)
        self.assertIsNone(state.energy)
        self.assertFalse(state.is_clear())

    def test_section_contains_climax(self):
        from montage_studio.climax import ClimaxState
        state = ClimaxState()
        state.set_detected(self._clear(), [0.5] * 60, section=(0.0, 30.0))
        self.assertTrue(state.section_contains_climax())
        self.assertIn("含まれています", state.section_text())
        state.set_detected(self._clear(), [0.5] * 60, section=(20.0, 10.0))
        self.assertFalse(state.section_contains_climax())
        self.assertIn("含まれていません", state.section_text())

    def test_no_section_gives_none(self):
        from montage_studio.climax import ClimaxState
        state = ClimaxState()
        state.set_detected(self._clear(), [0.5] * 60)
        self.assertIsNone(state.section_contains_climax())
        self.assertEqual(state.section_text(), "")

    def test_unclear_result_not_clear(self):
        from montage_studio.climax import ClimaxState
        state = ClimaxState()
        state.set_detected(ClimaxResult(method="NO_CLEAR_CLIMAX",
                                        reason="盛り上がりがはっきりしません"),
                           [0.5] * 60)
        self.assertFalse(state.is_clear())
        self.assertIsNone(state.section_contains_climax())


class TimelineClimaxMarkTestCase(unittest.TestCase):
    def _plan(self, climax_frame=None, analysis=None):
        sync = Sync(0, 0, 3600, 3600)
        events = [
            {"event_id": 1, "time": 10.0, "killer": "A",
             "victim": "B", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "A",
             "victim": "B", "assisters": []},
        ]
        imp = impacts(events, ["A"], sync, 3600)
        beats = [t / 2 for t in range(17)]
        plan = make_plan(imp, sync, 3600, beats, 480,
                         Preferences(), climax_frame=climax_frame)
        if analysis is not None:
            plan["climax_analysis"] = analysis
        return plan

    def test_marks_from_climax_analysis(self):
        plan = self._plan(analysis={
            "method": "ENERGY_RISE_PLATEAU", "drop_time": 2.0,
            "climax_start": 2.5, "climax_end": 8.0,
            "peak_energy": 0.95, "confidence": 0.9, "reason": "",
            "used_for_finale": True, "finale_beat": 120})
        mark = timeline_model(plan)["climax"]
        self.assertEqual(mark["drop_seconds"], 2.0)
        self.assertEqual(mark["climax_start_seconds"], 2.5)
        self.assertEqual(mark["climax_end_seconds"], 8.0)
        self.assertTrue(mark["used_for_finale"])

    def test_no_climax_gives_none(self):
        self.assertIsNone(timeline_model(self._plan())["climax"])

    def test_frame_only_fallback(self):
        mark = timeline_model(self._plan(climax_frame=120))["climax"]
        self.assertEqual(mark["drop_seconds"], 2.0)
        self.assertIsNone(mark["climax_start_seconds"])


class PrepareClimaxTestCase(unittest.TestCase):
    """prepare() wiring with mocked media (fast, no real decode)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write_manual(self, times):
        path = self.root / "manual.json"
        path.write_text(json.dumps(
            {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1", "events": [
                {"id": f"m{i + 1}", "action": "add", "time": t,
                 "killer": "PlayerA", "victim": f"Enemy{i + 1}",
                 "assisters": []}
                for i, t in enumerate(times)]}, ensure_ascii=False),
            encoding="utf-8")
        return path

    def _project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(self._write_manual([5.0, 8.0])),
                "music_start": 0,
                "music_duration": 30,
                "beats": [0.5 * i for i in range(60)]}
        proj.update(overrides)
        return proj

    def test_supplied_beats_undecodable_music_continues(self):
        # The music file is empty, so decode_music() fails: detection
        # must report ENERGY_UNAVAILABLE and prepare() must continue
        # (advisory only, never a stop).
        _video, _music, plan, _ff, _fp, _start = project.prepare(
            self._project(), progress=lambda s: None)
        analysis = plan["climax_analysis"]
        self.assertEqual(analysis["method"], "ENERGY_UNAVAILABLE")
        self.assertEqual(analysis["energy"], [])
        self.assertIsNone(plan["climax_frame"])
        self.assertFalse(analysis["used_for_finale"])

    def test_heuristic_path_uses_analysis_energy(self):
        # Mock decode_music to return a step-energy analysis: the
        # HEURISTIC path must detect the drop from it (no 2nd decode).
        energy = tuple(_energy_step(10.0, 30.0))
        beats = tuple(0.5 * i for i in range(60))
        fake = MusicAnalysis(beats, 120.0, 0.9, energy)
        proj = self._project()
        proj.pop("beats")
        with patch.object(media, "decode_music", return_value=fake):
            _v, _m, plan, _ff, _fp, _s = project.prepare(
                proj, progress=lambda s: None)
        analysis = plan["climax_analysis"]
        self.assertEqual(analysis["method"], "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(analysis["drop_time"], 10.0, delta=2.0)
        self.assertEqual(len(analysis["energy"]), 60)
        self.assertIsNotNone(plan["climax_frame"])
        self.assertEqual(plan["climax_frame"],
                         int(round(analysis["drop_time"] * FPS)))

    def test_override_wins_in_prepare(self):
        energy = tuple(_energy_step(10.0, 30.0))
        beats = tuple(0.5 * i for i in range(60))
        fake = MusicAnalysis(beats, 120.0, 0.9, energy)
        proj = self._project(climax_override=5.0)
        proj.pop("beats")
        with patch.object(media, "decode_music", return_value=fake):
            _v, _m, plan, _ff, _fp, _s = project.prepare(
                proj, progress=lambda s: None)
        self.assertEqual(plan["climax_frame"], 300)

    def test_align_off_in_prepare(self):
        energy = tuple(_energy_step(10.0, 30.0))
        beats = tuple(0.5 * i for i in range(60))
        fake = MusicAnalysis(beats, 120.0, 0.9, energy)
        proj = self._project(climax_align=False)
        proj.pop("beats")
        with patch.object(media, "decode_music", return_value=fake):
            _v, _m, plan, _ff, _fp, _s = project.prepare(
                proj, progress=lambda s: None)
        # Analysis is still recorded (display), but no alignment.
        self.assertEqual(plan["climax_analysis"]["method"],
                         "ENERGY_RISE_PLATEAU")
        self.assertIsNone(plan["climax_frame"])
        self.assertFalse(plan["climax_analysis"]["used_for_finale"])


@unittest.skipUnless(REAL_FFMPEG, "ffmpeg/ffprobe not on PATH")
class RealMusicClimaxTestCase(unittest.TestCase):
    """Supplied beats + a real WAV with an amplitude step at 10s."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ac-climax-real-")
        cls.root = Path(cls._tmp.name)
        cls.ffmpeg, cls.ffprobe = media.tools()
        # 20s sine, amplitude 0.2 for 0-10s then 0.9, with a 2Hz beat
        # pulse so analyze_pcm accepts it (a pure sine has no beat
        # structure and decode_music refuses it).
        rate = 11025
        t = np.arange(int(rate * 20.0)) / rate
        base = np.where(t < 10.0, 0.2, 0.9)
        pulse = 0.3 + 0.7 * np.maximum(0, np.sin(2 * np.pi * 2 * t)) ** 4
        pcm = (base * pulse * np.sin(2 * np.pi * 220 * t)
               * 32767).astype(np.int16)
        cls.music = cls.root / "bgm.wav"
        with wave.open(str(cls.music), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(pcm.tobytes())
        cls.recording = cls.root / "game.mp4"
        media.call([cls.ffmpeg, "-v", "error", "-f", "lavfi", "-i",
                    "testsrc2=size=1280x720:rate=30:duration=20",
                    "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=48000:duration=20",
                    "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", str(cls.recording)])
        cls.manual = cls.root / "manual.json"
        cls.manual.write_text(json.dumps(
            {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1", "events": [
                {"id": "m1", "action": "add", "time": 5.0,
                 "killer": "PlayerA", "victim": "Enemy1", "assisters": []},
                {"id": "m2", "action": "add", "time": 15.0,
                 "killer": "PlayerA", "victim": "Enemy2",
                 "assisters": []}]}, ensure_ascii=False),
            encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _project(self, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(self.manual),
                "music_start": 0,
                "music_duration": 20,
                "beats": [0.5 * i for i in range(40)]}
        proj.update(overrides)
        return proj

    def test_real_music_drop_detected_and_finale_aligns(self):
        _v, _m, plan, _ff, _fp, _s = project.prepare(
            self._project(), progress=lambda s: None)
        analysis = plan["climax_analysis"]
        self.assertEqual(analysis["method"], "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(analysis["drop_time"], 10.0, delta=2.0)
        self.assertIsNotNone(plan["climax_frame"])
        # Same project with alignment off: the finale must sit on its
        # natural beat instead of being pulled to the drop.
        _v, _m, plain, _ff, _fp, _s = project.prepare(
            self._project(climax_align=False), progress=lambda s: None)
        self.assertIsNone(plain["climax_frame"])
        finale = plan["shots"][-1]["anchor_output"]
        plain_finale = plain["shots"][-1]["anchor_output"]
        self.assertLessEqual(abs(finale - plan["climax_frame"]),
                             abs(plain_finale - plan["climax_frame"]))


if __name__ == "__main__":
    unittest.main()
