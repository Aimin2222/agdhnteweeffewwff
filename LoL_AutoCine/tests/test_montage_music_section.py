"""Music-section auto-selection (music-section-design.md).

New tests only; existing test files are untouched. Covers:
- choose_music_section() (drop at ~75%, edge clamps, no drop, no
  climax, short file, want < 4s, manual override),
- estimate_want_seconds() (formula, death filter, grouping, clamps),
- energy_curve() (step PCM, silent PCM, empty/non-finite PCM),
- prepare() wiring with mocked media (auto picks a section holding
  the drop; auto OFF keeps the manual section; flat/short/decode
  failure falls back with a reason and production continues; beatmap
  disables auto; the music-limit field is used as want_seconds; the
  chosen section always holds the plan output),
- GUI boundary headlessly (project_from_fields music_section_auto,
  _snapshot keeps the flag, MusicSectionState fill/edit machine),
- real-FFmpeg end-to-end: a real WAV with an amplitude step at 30s
  is auto-selected into a section holding the drop.
"""
import json
import shutil
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from montage_studio import media, project
from montage_studio.climax import (
    ClimaxResult, MusicSectionState, choose_music_section,
    detect_climax, estimate_want_seconds,
)
from montage_studio.desktop import project_from_fields
from montage_studio.media import MediaError
from montage_studio.music import MusicAnalysis, energy_curve
from montage_studio.planner import (
    FPS, Impact, PlanError, Preferences, Sync, impacts, make_plan,
)
from montage_studio.production import _snapshot

REAL_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))

FAKE_PROBE = {
    "streams": [
        {"codec_type": "video", "duration": "120"},
        {"codec_type": "audio", "duration": "120"},
    ],
    "format": {"duration": "120"},
}


def _clear_result(drop_time=90.0, climax_start=91.0):
    return ClimaxResult(method="ENERGY_RISE_PLATEAU", drop_time=drop_time,
                        climax_start=climax_start, climax_end=120.0,
                        peak_energy=1.0, confidence=0.9,
                        reason="ドロップ 90.0秒")


def _step_pcm(step_seconds=30.0, total_seconds=120.0, low=0.2, high=0.9):
    """Raw float32 PCM (11025Hz): quiet, then a sharp step to loud."""
    rate = 11025
    t = np.arange(int(rate * total_seconds)) / rate
    base = np.where(t < step_seconds, low, high)
    return (base * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


class ChooseMusicSectionTestCase(unittest.TestCase):
    def test_drop_at_75_percent(self):
        start, duration = choose_music_section(
            180.0, _clear_result(90.0), 60.0)
        self.assertAlmostEqual(start, 45.0)
        self.assertAlmostEqual(duration, 60.0)
        # The drop sits at 75% of the chosen section.
        self.assertAlmostEqual((90.0 - start) / duration, 0.75)

    def test_drop_near_start_clamps_to_zero(self):
        start, duration = choose_music_section(
            180.0, _clear_result(10.0), 60.0)
        self.assertAlmostEqual(start, 0.0)
        self.assertAlmostEqual(duration, 60.0)

    def test_drop_near_end_clamps_to_file_end(self):
        start, duration = choose_music_section(
            180.0, _clear_result(175.0), 60.0)
        self.assertAlmostEqual(start, 120.0)
        self.assertAlmostEqual(duration, 60.0)
        self.assertAlmostEqual(start + duration, 180.0)

    def test_no_drop_uses_climax_start(self):
        result = _clear_result(drop_time=None, climax_start=60.0)
        start, duration = choose_music_section(180.0, result, 60.0)
        self.assertAlmostEqual(start, 15.0)
        self.assertAlmostEqual(duration, 60.0)

    def test_no_climax_returns_head_section(self):
        result = ClimaxResult(method="NO_CLEAR_CLIMAX")
        start, duration = choose_music_section(180.0, result, 60.0)
        self.assertAlmostEqual(start, 0.0)
        self.assertAlmostEqual(duration, 60.0)

    def test_no_climax_result_returns_head_section(self):
        start, duration = choose_music_section(180.0, None, 60.0)
        self.assertAlmostEqual(start, 0.0)
        self.assertAlmostEqual(duration, 60.0)

    def test_file_shorter_than_want_uses_whole_file(self):
        start, duration = choose_music_section(
            30.0, _clear_result(10.0), 60.0)
        self.assertAlmostEqual(start, 0.0)
        self.assertAlmostEqual(duration, 30.0)

    def test_file_under_4s_returns_whole_file(self):
        start, duration = choose_music_section(
            3.0, _clear_result(1.0), 60.0)
        self.assertAlmostEqual(start, 0.0)
        self.assertAlmostEqual(duration, 3.0)

    def test_want_under_4s_raises(self):
        with self.assertRaises(PlanError):
            choose_music_section(180.0, _clear_result(90.0), 3.0)

    def test_override_drop_is_used(self):
        # The caller replaces drop_time with the manual override; the
        # section is chosen around that time.
        result = ClimaxResult(method="ENERGY_RISE_PLATEAU",
                              drop_time=50.0, climax_start=51.0,
                              climax_end=80.0, peak_energy=1.0,
                              confidence=0.9)
        start, duration = choose_music_section(180.0, result, 60.0)
        self.assertAlmostEqual(start, 5.0)
        self.assertAlmostEqual(duration, 60.0)
        self.assertAlmostEqual((50.0 - start) / duration, 0.75)

    def test_section_stays_inside_file(self):
        for drop in (0.0, 30.0, 90.0, 150.0, 179.0):
            start, duration = choose_music_section(
                180.0, _clear_result(drop), 60.0)
            self.assertGreaterEqual(start, 0.0)
            self.assertLessEqual(start + duration, 180.0 + 1e-9)
            self.assertLessEqual(duration, 60.0)
            self.assertGreaterEqual(duration, 4.0)


class EstimateWantSecondsTestCase(unittest.TestCase):
    def _impacts(self, times, roles=None):
        roles = roles or ["kill"] * len(times)
        return [Impact(f"e{i}", t, int(t * FPS), r)
                for i, (t, r) in enumerate(zip(times, roles))]

    def test_one_group_formula(self):
        # fix63: want = estimated on-screen seconds of the
        # adopted groups + 2.0 slack (not the match-time span
        # + pre/post).  Kills 5.0-6.0s chain into one finale
        # group: span 1.0 + 3.0 finale + 2.0 slack.
        want = estimate_want_seconds(
            self._impacts([5.0, 6.0]), Preferences(), 120.0)
        self.assertAlmostEqual(want, 6.0)

    def test_two_groups_formula(self):
        # Kills 5.0s and 20.0s: 15s apart > 8s chain gap, so
        # two groups: single 2.6 + finale 3.0 + 2.0 slack.
        # (5.0/8.0 now chain into one scene in fix63.)
        want = estimate_want_seconds(
            self._impacts([5.0, 20.0]), Preferences(), 120.0)
        self.assertAlmostEqual(want, 7.6)
        chained = estimate_want_seconds(
            self._impacts([5.0, 8.0]), Preferences(), 120.0)
        self.assertAlmostEqual(chained, 8.0)  # span 3+3+2

    def test_deaths_excluded(self):
        # Only a death with include_deaths=False: no candidates.
        with self.assertRaises(PlanError):
            estimate_want_seconds(
                self._impacts([5.0], ["death"]), Preferences(), 120.0)
        # A death plus a kill: only the kill counts.
        want = estimate_want_seconds(
            self._impacts([5.0, 20.0], ["death", "kill"]),
            Preferences(), 120.0)
        self.assertAlmostEqual(want, 5.0)  # finale 3.0 + slack

    def test_deaths_included(self):
        prefs = Preferences(include_deaths=True)
        want = estimate_want_seconds(
            self._impacts([5.0, 20.0], ["death", "kill"]),
            prefs, 120.0)
        # Death scene 2.1 + finale kill 3.0 + 2.0 slack; the
        # 15s match-time gap no longer inflates the section.
        self.assertAlmostEqual(want, 7.1)

    def test_clamp_to_900(self):
        # Explicit kill+assist adopts every scene, so a huge
        # scene list still clamps the section to 900s.  (In
        # auto the 25-30s target caps it far below this.)
        times = [100.0 + 60.0 * i for i in range(400)]
        want = estimate_want_seconds(
            self._impacts(times),
            Preferences(scene_scope="kill_assist"), 2000.0)
        self.assertAlmostEqual(want, 900.0)
        auto = estimate_want_seconds(
            self._impacts(times),
            Preferences(scene_scope="auto"), 2000.0)
        self.assertLessEqual(auto, 32.0)

    def test_clamp_to_file_duration(self):
        want = estimate_want_seconds(
            self._impacts([5.0, 8.0]), Preferences(), 8.0)
        self.assertAlmostEqual(want, 8.0)

    def test_clamp_to_minimum_4(self):
        # A single kill: finale 3.0 + 2.0 slack = 5.0, >= 4.
        # A zero-range estimate cannot go below 4 either.
        want = estimate_want_seconds(
            self._impacts([5.0]), Preferences(), 120.0)
        self.assertGreaterEqual(want, 4.0)

    def test_no_candidates_raises(self):
        with self.assertRaises(PlanError):
            estimate_want_seconds([], Preferences(), 120.0)


class EnergyCurveTestCase(unittest.TestCase):
    def test_step_pcm_curve(self):
        curve = energy_curve(_step_pcm(30.0, 120.0))
        # 241 bins, not 240: the last partial 0.5s block counts, the
        # same as analyze_pcm()'s energy loop.
        self.assertEqual(len(curve), 241)  # 0.5s bins over 120s
        self.assertTrue(all(0.0 <= v <= 1.0 for v in curve))
        # Quiet before the step, loud after it.
        self.assertLess(max(curve[:50]), 0.4)
        self.assertGreater(min(curve[70:]), 0.9)
        # The curve is what detect_climax() reads: it must find the
        # step at 30s.
        result = detect_climax(curve)
        self.assertEqual(result.method, "ENERGY_RISE_PLATEAU")
        self.assertAlmostEqual(result.drop_time, 30.0, delta=2.0)

    def test_silent_pcm_all_zeros_no_error(self):
        pcm = np.zeros(11025 * 10, dtype=np.float32)
        curve = energy_curve(pcm)
        self.assertEqual(len(curve), 21)  # ceil(10s / 0.5s) + partial block
        self.assertTrue(all(v == 0.0 for v in curve))

    def test_empty_pcm_raises(self):
        with self.assertRaises(PlanError):
            energy_curve(np.zeros(0, dtype=np.float32))

    def test_non_finite_pcm_raises(self):
        pcm = np.ones(11025 * 5, dtype=np.float32)
        pcm[100] = np.nan
        with self.assertRaises(PlanError):
            energy_curve(pcm)

    def test_short_pcm_one_bin(self):
        # Exactly one 0.5s block (5512 samples) still yields a curve.
        pcm = (0.5 * np.sin(2 * np.pi * 220
                            * np.arange(5512) / 11025)).astype(np.float32)
        curve = energy_curve(pcm)
        self.assertEqual(len(curve), 1)
        self.assertGreater(curve[0], 0.0)


class PrepareMusicSectionTestCase(unittest.TestCase):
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

    def _project(self, times=(5.0, 6.0), **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "manual_events_json": str(self._write_manual(list(times))),
                "music_start": 0}
        proj.update(overrides)
        return proj

    def _fake_section_analysis(self):
        # Stand-in for a longer section's beat analysis: beats every
        # 0.5s and a step energy curve (drop at 10s) so the section
        # climax detection can run.
        energy = tuple(
            0.17 if i * 0.5 < 10.0 else 1.0 for i in range(60))
        beats = tuple(0.5 * i for i in range(60))
        return MusicAnalysis(beats, 120.0, 0.9, energy)

    def _run(self, proj, pcm):
        with patch.object(media, "decode_pcm", return_value=pcm), \
                patch.object(media, "decode_music",
                             return_value=self._fake_section_analysis()):
            return project.prepare(proj, progress=lambda s: None)

    def test_auto_selects_section_holding_drop(self):
        _v, _m, plan, _ff, _fp, start = self._run(
            self._project(music_section_auto=True),
            _step_pcm(30.0, 120.0))
        section = plan["music_section"]
        self.assertEqual(section["mode"], "AUTO")
        self.assertFalse(section["fallback"])
        self.assertAlmostEqual(section["climax"]["drop_time"], 30.0, delta=2.0)
        # fix63 want: chained finale group (span 1 + 3) + slack.
        self.assertAlmostEqual(section["want_seconds"], 6.0)
        # The drop sits inside the chosen section, at ~75% of it
        # (measured against the DETECTED drop: the section is built
        # around what the detector found).
        detected = section["climax"]["drop_time"]
        self.assertLessEqual(section["start"], detected)
        self.assertLessEqual(detected,
                             section["start"] + section["duration"])
        self.assertAlmostEqual(
            (detected - section["start"]) / section["duration"],
            0.75, delta=0.05)
        # The true drop (30s) is inside the section too.
        self.assertLessEqual(section["start"], 30.0)
        self.assertLessEqual(30.0, section["start"] + section["duration"])
        self.assertAlmostEqual(
            plan["music_analysis"]["start_seconds"], section["start"])
        self.assertAlmostEqual(start, section["start"])
        # The section detection (finale alignment) still ran.
        self.assertEqual(plan["climax_analysis"]["method"],
                         "ENERGY_RISE_PLATEAU")

    def test_auto_off_keeps_manual_section(self):
        _v, _m, plan, _ff, _fp, start = self._run(
            self._project(), _step_pcm(30.0, 120.0))
        section = plan["music_section"]
        self.assertEqual(section["mode"], "MANUAL")
        self.assertEqual(section["start"], 0.0)
        self.assertEqual(section["duration"], 120.0)
        self.assertIn("手動", section["reason"])
        self.assertAlmostEqual(start, 0.0)

    def test_flat_music_fallback_energy_window(self):
        pcm = (0.5 * np.sin(2 * np.pi * 220
                            * np.arange(11025 * 120) / 11025)
               ).astype(np.float32)
        _v, _m, plan, _ff, _fp, _s = self._run(
            self._project(music_section_auto=True), pcm)
        section = plan["music_section"]
        self.assertEqual(section["mode"], "AUTO")
        self.assertTrue(section["fallback"])
        self.assertEqual(section["climax"]["method"], "NO_CLEAR_CLIMAX")
        # fix63: no clear climax picks the highest-energy
        # window of the wanted length instead of always the
        # head; a near-flat curve may land anywhere, but the
        # section stays inside the file and the reason names
        # the section actually chosen.
        self.assertGreaterEqual(section["start"], 0.0)
        self.assertLessEqual(
            section["start"] + section["duration"], 120.0)
        self.assertIn("区間", section["reason"])
        # Production continues: a plan was still made.
        self.assertTrue(plan["shots"])

    def test_decode_failure_falls_back_to_manual(self):
        with patch.object(media, "decode_pcm",
                          side_effect=MediaError("no audio")), \
                patch.object(media, "decode_music",
                             return_value=self._fake_section_analysis()):
            _v, _m, plan, _ff, _fp, _s = project.prepare(
                self._project(music_section_auto=True),
                progress=lambda s: None)
        section = plan["music_section"]
        self.assertEqual(section["mode"], "AUTO")
        self.assertTrue(section["fallback"])
        self.assertEqual(section["climax"]["method"], "ENERGY_UNAVAILABLE")
        self.assertIn("読み取れませんでした", section["reason"])
        self.assertTrue(plan["shots"])

    def test_beatmap_disables_auto(self):
        proj = self._project(music_section_auto=True,
                             beats=[0.5 * i for i in range(240)])
        _v, _m, plan, _ff, _fp, _s = self._run(proj, _step_pcm(30.0, 120.0))
        section = plan["music_section"]
        self.assertEqual(section["mode"], "MANUAL")
        self.assertIn("ビートマップ", section["reason"])
        self.assertEqual(section["start"], 0.0)

    def test_music_limit_used_as_want(self):
        _v, _m, plan, _ff, _fp, _s = self._run(
            self._project(music_section_auto=True, music_duration=20),
            _step_pcm(30.0, 120.0))
        section = plan["music_section"]
        self.assertEqual(section["want_seconds"], 20.0)
        # Drop 30s at 75% of a 20s section: start = 30 - 15 = 15.
        self.assertAlmostEqual(section["start"], 15.0, delta=2.0)
        self.assertAlmostEqual(section["duration"], 20.0)

    def test_music_limit_under_4s_rejected(self):
        # fix39 spec: a section under 4s is clamped into range
        # (rounded up to the 4s floor) and production continues
        # instead of stopping.
        _v, _m, plan, _ff, _fp, _s = self._run(
            self._project(music_section_auto=True, music_duration=3),
            _step_pcm(30.0, 120.0))
        self.assertTrue(plan["shots"])
        section = plan["music_section"]
        self.assertGreaterEqual(section["duration"], 4.0)
        self.assertGreaterEqual(section["start"], 0.0)
        self.assertLessEqual(
            section["start"] + section["duration"], 120.0)

    def test_override_drop_used_for_section(self):
        _v, _m, plan, _ff, _fp, _s = self._run(
            self._project(music_section_auto=True, climax_override=50.0),
            _step_pcm(30.0, 120.0))
        section = plan["music_section"]
        self.assertEqual(section["climax"]["drop_time"], 50.0)
        # Drop 50s at 75% of the 6.0s section: start = 45.5.
        self.assertAlmostEqual(section["start"], 45.5, delta=1.0)
        self.assertIn("手動で指定したクライマックス時刻", section["reason"])
        # The override was consumed as a file-absolute drop for the
        # section choice, so prepare() must NOT re-apply it as a
        # section-relative time for the finale (50s is outside the
        # 6.0s section): the plan is still made.
        self.assertTrue(plan["shots"])
        self.assertTrue(section["override_used"])

    def test_chosen_section_holds_plan_output(self):
        # Several kill spacings: the estimated want must always cover
        # the plan output (the estimate is generous by construction).
        for times in ((5.0, 6.0), (5.0, 8.0), (5.0, 15.0)):
            with self.subTest(times=times):
                _v, _m, plan, _ff, _fp, _s = self._run(
                    self._project(times, music_section_auto=True),
                    _step_pcm(30.0, 120.0))
                section = plan["music_section"]
                output = plan["duration_frames"] / FPS
                self.assertLessEqual(output, section["duration"] + 1e-9)
                self.assertLessEqual(output, section["want_seconds"] + 1e-9)


class ProjectFromFieldsMusicSectionTestCase(unittest.TestCase):
    def _values(self, **overrides):
        values = {"input_mode": "recording_only", "recording": "r.mp4",
                  "music": "m.mp3", "aliases": "PlayerA",
                  "music_start": "0"}
        values.update(overrides)
        return values

    def test_auto_on_sets_flag(self):
        proj = project_from_fields(
            self._values(music_section_auto=True))
        self.assertTrue(proj["music_section_auto"])

    def test_auto_absent_means_off(self):
        proj = project_from_fields(self._values())
        self.assertNotIn("music_section_auto", proj)

    def test_auto_false_means_off(self):
        proj = project_from_fields(
            self._values(music_section_auto=False))
        self.assertNotIn("music_section_auto", proj)


class SnapshotMusicSectionTestCase(unittest.TestCase):
    def test_snapshot_keeps_auto_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = root / "game.mp4"
            mus = root / "bgm.mp3"
            rec.write_bytes(b"")
            mus.write_bytes(b"")
            proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                    "recording": str(rec), "music": str(mus),
                    "music_section_auto": True,
                    "climax_align": True, "climax_override": 5.0}
            snap = _snapshot(proj)
            self.assertTrue(snap["music_section_auto"])
            # The climax keys are still kept alongside it.
            self.assertTrue(snap["climax_align"])
            self.assertEqual(snap["climax_override"], 5.0)

    def test_snapshot_without_flag_has_no_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rec = root / "game.mp4"
            mus = root / "bgm.mp3"
            rec.write_bytes(b"")
            mus.write_bytes(b"")
            proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                    "recording": str(rec), "music": str(mus)}
            self.assertNotIn("music_section_auto", _snapshot(proj))


class MusicSectionStateTestCase(unittest.TestCase):
    """Headless GUI state machine (ClimaxState-like, no tkinter)."""

    def _auto_section(self):
        return {"mode": "AUTO", "start": 24.675, "duration": 7.1,
                "want_seconds": 7.1,
                "climax": {"method": "ENERGY_RISE_PLATEAU"},
                "reason": "楽曲 0:24〜0:31（ドロップ 0:30 を含む区間）",
                "fallback": False}

    def test_initial_status_is_manual(self):
        state = MusicSectionState()
        self.assertEqual(state.status, MusicSectionState.MANUAL_STATUS)

    def test_apply_auto_section_fills_fields(self):
        state = MusicSectionState()
        filled = state.apply_section(self._auto_section())
        self.assertEqual(filled, ("24.675", "7.1"))
        self.assertIn("自動選択", state.status)
        self.assertIn("0:24", state.status)

    def test_apply_manual_section_fills_nothing(self):
        state = MusicSectionState()
        filled = state.apply_section(
            {"mode": "MANUAL", "start": 0.0, "duration": 30.0,
             "reason": "楽曲の区間は手動で指定しています"})
        self.assertIsNone(filled)
        self.assertEqual(state.status, "楽曲の区間は手動で指定しています")

    def test_apply_none_fills_nothing(self):
        state = MusicSectionState()
        self.assertIsNone(state.apply_section(None))
        self.assertEqual(state.status, MusicSectionState.MANUAL_STATUS)

    def test_field_edit_turns_auto_off(self):
        state = MusicSectionState()
        self.assertTrue(state.on_field_edited(auto_on=True))
        self.assertEqual(state.status, MusicSectionState.EDITED_STATUS)

    def test_field_edit_while_off_does_nothing(self):
        state = MusicSectionState()
        self.assertFalse(state.on_field_edited(auto_on=False))
        self.assertEqual(state.status, MusicSectionState.MANUAL_STATUS)

    def test_field_edit_while_filling_ignored(self):
        state = MusicSectionState()
        state.begin_fill()
        try:
            self.assertFalse(state.on_field_edited(auto_on=True))
        finally:
            state.end_fill()
        self.assertEqual(state.status, MusicSectionState.MANUAL_STATUS)
        # After the fill ends, a real edit turns auto off again.
        self.assertTrue(state.on_field_edited(auto_on=True))


@unittest.skipUnless(REAL_FFMPEG, "ffmpeg/ffprobe not on PATH")
class RealMusicSectionTestCase(unittest.TestCase):
    """Real FFmpeg: a WAV with an amplitude step at 30s is
    auto-selected into a section holding the drop."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="ac-music-real-")
        cls.root = Path(cls._tmp.name)
        cls.ffmpeg, cls.ffprobe = media.tools()
        # 90s sine, amplitude 0.4 for 0-30s then 0.9, with a deep 2Hz
        # beat pulse so analyze_pcm accepts the short auto-selected
        # section containing the step: with a shallow pulse and a big
        # step, the step transient dominates the onset autocorrelation
        # and the beat confidence falls below 0.22 (measured: 0.109
        # for a 0.2/0.9 step with a 0.3-1.0 pulse on a 9.2s section).
        rate = 11025
        t = np.arange(int(rate * 90.0)) / rate
        base = np.where(t < 30.0, 0.4, 0.9)
        pulse = 0.1 + 0.9 * np.maximum(0, np.sin(2 * np.pi * 2 * t)) ** 4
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
                 "killer": "PlayerA", "victim": "Enemy1",
                 "assisters": []},
                {"id": "m2", "action": "add", "time": 8.0,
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
                "music_section_auto": True}
        proj.update(overrides)
        return proj

    def test_real_music_drop_inside_chosen_section(self):
        _v, _m, plan, _ff, _fp, start = project.prepare(
            self._project(), progress=lambda s: None)
        section = plan["music_section"]
        self.assertEqual(section["mode"], "AUTO")
        self.assertFalse(section["fallback"])
        self.assertAlmostEqual(section["climax"]["drop_time"], 30.0, delta=2.0)
        self.assertLessEqual(section["start"], 30.0)
        self.assertLessEqual(30.0,
                             section["start"] + section["duration"])
        self.assertAlmostEqual(
            plan["music_analysis"]["start_seconds"], section["start"])
        self.assertAlmostEqual(start, section["start"])
        # The section detection ran on the chosen section.
        self.assertIn("method", plan["climax_analysis"])


if __name__ == "__main__":
    unittest.main()
