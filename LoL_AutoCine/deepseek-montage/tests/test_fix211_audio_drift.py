"""fix211: audio drift only.  No volume raise anywhere:
recording/session volume untouched, no game-audio boost,
no ducking/fades/master raise (fix210 rules unchanged).
montage_49 ear verdict: overall drift + game inaudible.
"""
import math
import os
import struct
import sys
import tempfile
import unittest
import wave

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from montage_studio import one_click as oc


def _segs(speed=0.55, dur=8.0):
    return [{"start": 0.0, "end": dur, "speed": speed}]


def _bed(speed):
    shot = {"start": 0.0, "end": 8.0, "anchor_time": 4.0}
    anchors = [{"t": 0.5, "boundary": 0.3, "kind": "onset"}]
    return oc._game_audio_bed_window(
        shot, 8.0, 8.0 / speed, _segs(speed), anchors=anchors)


class TestMeanBasis(unittest.TestCase):
    def test_bed_1x_uses_active_windows(self):
        # fix211 bug: bed_1x was missing, BGM over-cut.
        self.assertEqual(
            oc._game_mean_basis("bed_1x", -42.0),
            "active_windows")
        for mode in ("anchored_1x", "mixed",
                     "passthrough_1x"):
            self.assertEqual(
                oc._game_mean_basis(mode, -42.0),
                "active_windows")

    def test_warped_and_unmeasured_use_track(self):
        self.assertEqual(
            oc._game_mean_basis("warped", -42.0), "track")
        self.assertEqual(
            oc._game_mean_basis("bed_1x", None), "track")
        self.assertEqual(
            oc._game_mean_basis(None, -42.0), "track")


class TestChunkEdgeCap(unittest.TestCase):
    def test_cap_is_40ms(self):
        self.assertEqual(oc.FIX211_CHUNK_EDGE_MAX_S, 0.040)

    def test_edge_drift_within_40ms_typical_speeds(self):
        for speed in (0.55, 0.7, 0.85, 1.12):
            windows, info = _bed(speed)
            self.assertTrue(windows, speed)
            self.assertLessEqual(
                info["drift"]["chunk_edge_max_abs_ms"],
                40.0, speed)

    def test_kill_anchor_stays_exact(self):
        for speed in (0.55, 0.85):
            windows, info = _bed(speed)
            kill = [w for w in windows
                    if w.get("anchor_kind") == "kill"]
            self.assertTrue(kill, speed)
            self.assertAlmostEqual(
                kill[0]["anchor_out"], 4.0 / speed, places=2)
            self.assertEqual(info["drift"]["kill_ms"], 0.0)

    def test_no_fades_on_windows(self):
        windows, _ = _bed(0.55)
        self.assertTrue(all(
            not w.get("fade_in") and not w.get("fade_out")
            for w in windows))

    def test_mapping_switch_off_restores_old_drift(self):
        os.environ["MONTAGE_GAME_AUDIO_MAPPING"] = "0"
        try:
            _, info = _bed(0.55)
            self.assertGreater(
                info["drift"]["chunk_edge_max_abs_ms"], 40.0)
        finally:
            del os.environ["MONTAGE_GAME_AUDIO_MAPPING"]


class TestAudibilityWarn(unittest.TestCase):
    def test_below_floor_warns(self):
        self.assertTrue(oc._audibility_warn(-42.0))
        self.assertTrue(oc._audibility_warn(-38.1))

    def test_above_floor_and_unmeasured_no_warn(self):
        self.assertFalse(oc._audibility_warn(-30.0))
        self.assertFalse(oc._audibility_warn(-38.0))
        self.assertFalse(oc._audibility_warn(None))


class TestMissingReason(unittest.TestCase):
    def test_usable_shot_none(self):
        shot = {"game_audio": {"mode": "process_loopback"}}
        self.assertIsNone(
            oc._missing_game_audio_reason(shot, "seg.wav"))

    def test_anchor_missing_muted(self):
        shot = {"game_audio": {"mode": "process_loopback",
                               "anchor_missing": True}}
        self.assertEqual(
            oc._missing_game_audio_reason(shot, "seg.wav"),
            "anchor_missing")

    def test_explicit_reason_wins(self):
        shot = {"game_audio": {
            "mode": "bgm_only",
            "missing_reason": "silent"}}
        self.assertEqual(
            oc._missing_game_audio_reason(shot, None),
            "silent")

    def test_silent_and_capture_failed(self):
        self.assertEqual(oc._missing_game_audio_reason(
            {"game_audio": {"mode": "bgm_only",
                            "silent": True}}, None), "silent")
        self.assertTrue(oc._missing_game_audio_reason(
            {"game_audio": {"mode": "bgm_only",
                            "capture_error": "x"}}, None
        ).startswith("capture_failed"))

    def test_no_diag(self):
        self.assertEqual(
            oc._missing_game_audio_reason({}, None),
            "no_game_audio_diag")


class TestOnsetSensitivity(unittest.TestCase):
    def _wav(self, bursts):
        rate = 48000
        dur = 4.0
        vals = []
        for i in range(int(rate * dur)):
            t = i / rate
            amp = 28  # quiet background, rms ~20
            for bt in bursts:
                if bt <= t < bt + 0.08:
                    amp = 75  # burst rms ~53 (< old floor 60)
            vals.append(int(amp * math.sin(
                2 * math.pi * 440 * t)))
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        with wave.open(path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(struct.pack(
                "<%dh" % len(vals), *vals))
        return path

    def test_quiet_bursts_detected(self):
        path = self._wav([1.0, 2.0, 3.0])
        try:
            onsets = oc._detect_audio_onsets(path)
            self.assertGreaterEqual(len(onsets), 3)
        finally:
            os.unlink(path)

    def test_constant_quiet_no_onsets(self):
        path = self._wav([])
        try:
            self.assertEqual(oc._detect_audio_onsets(path),
                             [])
        finally:
            os.unlink(path)


class TestNoVolumeRaise(unittest.TestCase):
    def test_leveling_never_boosts(self):
        self.assertEqual(
            oc._leveling_gain_db(-50.0, -30.0), 0.0)

    def test_balance_never_boosts_game(self):
        bal = oc._game_balance(-42.0, -12.0, 0.9, 0.55)
        self.assertLessEqual(bal["game_extra_gain_db"], 0.0)
        self.assertGreater(bal["bgm_cut_db"], 0.0)
        self.assertGreaterEqual(
            bal["achieved_offset_db"], -2.0)
        self.assertLessEqual(
            bal["achieved_offset_db"], -1.5)


if __name__ == "__main__":
    unittest.main()
