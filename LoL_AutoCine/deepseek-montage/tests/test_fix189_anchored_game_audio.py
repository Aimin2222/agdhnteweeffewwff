"""fix189: anchored 1x game-audio placement.

Synthetic 1x capture wavs with known burst onsets prove:
kill/skill anchors land on the output frame (<=20ms),
event duration is NOT tempo-warped in slow or fast
segments, gaps outside windows are silent in the game
track, window fades prevent clicks, and the old warped
build still exists behind the switch.
"""
import math
import os
import random
import shutil
import struct
import subprocess
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path

try:
    from montage_studio import one_click as oc
except Exception:  # VM staging layout (stage189/)
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = Path(__file__).resolve().parents[1] / "stage189" / "one_click.py"
    _spec = importlib.util.spec_from_file_location("one_click189", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

RATE = 48000


def write_capture(path, dur, bursts, bg_amp=0.3, bg_hz=220.0):
    """Stereo PCM16: constant bg tone + sine bursts.

    bursts: [(start_s, dur_s, hz, amp)] in capture time.
    """
    n = int(dur * RATE)
    frames = bytearray()
    for i in range(n):
        t = i / RATE
        v = bg_amp * math.sin(2 * math.pi * bg_hz * t)
        for bs, bd, hz, amp in bursts:
            if bs <= t < bs + bd:
                v += amp * math.sin(2 * math.pi * hz * (t - bs))
        s = max(-32767, min(32767, int(v * 32767)))
        frames += struct.pack("<hh", s, s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(bytes(frames))


def read_track(path):
    """Decode any wav to mono float list via ffmpeg s16."""
    tmp = Path(str(path) + ".s16.wav")
    subprocess.run(
        [oc.FFMPEG, "-y", "-hide_banner", "-nostats",
         "-i", str(path), "-ac", "1", "-ar", str(RATE),
         "-c:a", "pcm_s16le", str(tmp)],
        check=True, capture_output=True, timeout=120)
    with wave.open(str(tmp), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    vals = struct.unpack("<%dh" % (len(raw) // 2), raw)
    return [v / 32768.0 for v in vals]


def envelope_onset(samples, lo, hi, thresh):
    """First 2ms block in [lo,hi] whose RMS exceeds thresh."""
    step = int(0.002 * RATE)
    i = int(lo * RATE)
    while i < int(hi * RATE):
        blk = samples[i:i + step]
        if blk and (sum(v * v for v in blk) / len(blk)) ** 0.5 > thresh:
            return i / RATE
        i += step
    return None


def envelope_span(samples, lo, hi, thresh):
    step = int(0.002 * RATE)
    hits = []
    i = int(lo * RATE)
    while i < int(hi * RATE):
        blk = samples[i:i + step]
        if blk and (sum(v * v for v in blk) / len(blk)) ** 0.5 > thresh:
            hits.append(i / RATE)
        i += step
    return (hits[0], hits[-1] + 0.002) if hits else (None, None)


def rms(samples, lo, hi):
    blk = samples[int(lo * RATE):int(hi * RATE)]
    return (sum(v * v for v in blk) / max(1, len(blk))) ** 0.5


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),
                     "ffmpeg/ffprobe required")
class AnchoredTrack(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="fix189-"))
        self.addCleanup(shutil.rmtree, self.dir, True)

    def build(self, shots, rendered, anchored=True):
        out = self.dir / "game_track.wav"
        path, diag = oc._build_game_audio_track(
            shots, rendered, [["cut", 0.0]] * len(shots),
            out, progress=lambda m: None, anchored=anchored)
        self.assertIsNotNone(path, diag)
        return read_track(path), diag

    def slow_shot(self):
        # src 6.5s, kill_src=4.0, cast_src=2.5; ramp fast
        # 1.12 -> slow 0.55 around kill -> 1.0 tail.
        # Slot 6.5s, so _ramp_segments scales speeds by
        # total_out/target = 6.857/6.5 (video parity).
        seg = self.dir / "seg_slow.wav"
        write_capture(seg, 6.5, [
            (2.5, 0.30, 660.0, 0.8),    # skill cast burst
            (3.2, 0.30, 990.0, 0.8),    # between windows: must vanish
            (4.0, 0.30, 880.0, 0.8),    # kill burst
        ])
        shot = {
            "shot_id": "shot-001", "start": 100.0, "end": 106.5,
            "anchor_time": 104.0, "kill_time": 104.0,
            "pre_kill_seconds": 4.0, "skill_cast_time": 102.5,
            "speed_ramp": {"segments": [
                {"start": 0.0, "end": 3.55, "speed": 1.12},
                {"start": 3.55, "end": 4.45, "speed": 0.55},
                {"start": 4.45, "end": 6.5, "speed": 1.0}]},
            "game_audio": {"mode": "process_loopback",
                           "segment_source": str(seg)},
        }
        factor = (3.55 / 1.12 + 0.9 / 0.55 + 2.05) / 6.5
        kill_out = 3.55 / (1.12 * factor) + 0.45 / (0.55 * factor)
        cast_out = 2.5 / (1.12 * factor)
        return shot, kill_out, cast_out

    def test_slow_segment_anchor_duration_gaps_clicks(self):
        shot, kill_out, cast_out = self.slow_shot()
        samples, diag = self.build([shot], [("x.mp4", 6.5)])
        self.assertEqual(diag["placement_mode"], "anchored_1x")
        peak = max(abs(v) for v in samples)
        thresh = 0.25 * peak
        # kill burst onset on the output kill frame
        onset = envelope_onset(samples, kill_out - 0.4,
                               kill_out + 0.4, thresh)
        self.assertIsNotNone(onset)
        err_ms = abs(onset - kill_out) * 1000
        print(f"\n[fix189] slow kill anchor err={err_ms:.1f}ms "
              f"expected={kill_out:.3f} onset={onset:.3f}")
        self.assertLessEqual(err_ms, 20.0)
        # skill burst onset on its output frame too
        onset = envelope_onset(samples, cast_out - 0.4,
                               cast_out + 0.4, thresh)
        self.assertIsNotNone(onset)
        err_ms = abs(onset - cast_out) * 1000
        print(f"[fix189] slow skill anchor err={err_ms:.1f}ms "
              f"expected={cast_out:.3f} onset={onset:.3f}")
        self.assertLessEqual(err_ms, 20.0)
        # kill event duration preserved at 1x (warped slow
        # would stretch 0.30s to ~0.52s)
        a, b = envelope_span(samples, kill_out - 0.2,
                             kill_out + 0.8, thresh)
        print(f"[fix189] slow kill burst span={b - a:.3f}s (src 0.300)")
        self.assertAlmostEqual(b - a, 0.30, delta=0.04)
        # gaps are silent despite constant bg tone in capture
        # (head gap, between-window gap incl. the 3.2s burst,
        # tail gap after kill window)
        for lo, hi in [(0.1, cast_out - 0.3),
                       (cast_out + 0.95, kill_out - 0.35),
                       (kill_out + 1.55, 6.4)]:
            g = rms(samples, lo, hi)
            print(f"[fix189] gap {lo:.2f}-{hi:.2f} rms={g:.5f} "
                  f"peak={peak:.3f}")
            self.assertLess(g, 0.01 * peak)
        # no click at kill-window start (bg tone present in
        # capture; 60ms fade must keep sample deltas small)
        wstart = kill_out - oc._ANCHORED_KILL_PRE_S
        i0 = int((wstart - 0.005) * RATE)
        i1 = int((wstart + 0.02) * RATE)
        max_delta = max(abs(samples[i + 1] - samples[i])
                        for i in range(i0, i1))
        print(f"[fix189] window-edge max delta={max_delta:.4f} "
              f"peak={peak:.3f}")
        self.assertLess(max_delta, 0.08 * peak)
        # balance basis: active-window mean ~ -20dB target,
        # whole-track mean lower (gaps), duty < 1
        print(f"[fix189] active_mean_db={diag['active_mean_db']} "
              f"track_mean_db={diag['mean_db']} "
              f"duty={diag['active_duty']}")
        self.assertAlmostEqual(diag["active_mean_db"], -20.0, delta=1.5)
        self.assertLess(diag["mean_db"], diag["active_mean_db"] - 2.0)
        self.assertLess(diag["active_duty"], 0.6)

    def test_fast_segment_same_behaviour(self):
        # whole shot fast 1.12x: src 6.0 -> slot 5.357,
        # kill_src=3.0 -> kill_out=2.679.  Warped audio
        # would shrink the 0.30s burst to 0.268s.
        seg = self.dir / "seg_fast.wav"
        write_capture(seg, 6.0, [(3.0, 0.30, 880.0, 0.8)])
        shot = {
            "shot_id": "shot-001", "start": 0.0, "end": 6.0,
            "anchor_time": 3.0, "kill_time": 3.0,
            "speed_ramp": {"segments": [
                {"start": 0.0, "end": 6.0, "speed": 1.12}]},
            "game_audio": {"mode": "process_loopback",
                           "segment_source": str(seg)},
        }
        slot = 6.0 / 1.12
        kill_out = 3.0 / 1.12
        samples, diag = self.build([shot], [("x.mp4", slot)])
        self.assertEqual(diag["placement_mode"], "anchored_1x")
        peak = max(abs(v) for v in samples)
        onset = envelope_onset(samples, kill_out - 0.4,
                               kill_out + 0.4, 0.25 * peak)
        self.assertIsNotNone(onset)
        err_ms = abs(onset - kill_out) * 1000
        print(f"\n[fix189] fast kill anchor err={err_ms:.1f}ms "
              f"expected={kill_out:.3f} onset={onset:.3f}")
        self.assertLessEqual(err_ms, 20.0)
        a, b = envelope_span(samples, kill_out - 0.2,
                             kill_out + 0.8, 0.25 * peak)
        print(f"[fix189] fast kill burst span={b - a:.3f}s (src 0.300)")
        self.assertAlmostEqual(b - a, 0.30, delta=0.04)
        self.assertLess(rms(samples, 0.1, kill_out - 0.4),
                        0.01 * peak)

    def test_warped_fallback_switch_still_works(self):
        shot, kill_out, _ = self.slow_shot()
        samples, diag = self.build([shot], [("x.mp4", 6.5)],
                                   anchored=False)
        self.assertEqual(diag["placement_mode"], "warped")
        peak = max(abs(v) for v in samples)
        # old behaviour: bg tone fills the whole slot and
        # the kill burst is stretched by the slow segment
        self.assertGreater(rms(samples, 0.1, 1.0), 0.05 * peak)
        a, b = envelope_span(samples, kill_out - 0.2,
                             kill_out + 0.9, 0.25 * peak)
        print(f"\n[fix189] warped kill burst span={b - a:.3f}s "
              f"(src 0.300, slow-stretched)")
        self.assertGreater(b - a, 0.40)

    def test_missing_kill_anchor_falls_back_per_shot(self):
        seg = self.dir / "seg_noanchor.wav"
        write_capture(seg, 4.0, [(2.0, 0.3, 880.0, 0.8)])
        shot = {
            "shot_id": "shot-001", "start": 10.0, "end": 14.0,
            "speed_ramp": {"segments": [
                {"start": 0.0, "end": 4.0, "speed": 0.6}]},
            "game_audio": {"mode": "process_loopback",
                           "segment_source": str(seg)},
        }
        samples, diag = self.build([shot], [("x.mp4", 4.0 / 0.6)])
        self.assertEqual(diag["placement_mode"], "warped")
        self.assertEqual(diag["leveling"][0]["fallback"],
                         "kill_anchor_missing")
        self.assertGreater(max(abs(v) for v in samples), 0.05)

    def test_adjacent_shots_no_leak_across_slot(self):
        # shot1 kill window would overflow its slot; it must
        # clamp there, and shot2's window lands at its own
        # offset with silence between (BGM-only gap).
        seg1 = self.dir / "seg_a.wav"
        write_capture(seg1, 6.0, [(5.8, 0.3, 880.0, 0.8)])
        seg2 = self.dir / "seg_b.wav"
        write_capture(seg2, 6.0, [(3.0, 0.3, 880.0, 0.8)])
        ramp = {"segments": [
            {"start": 0.0, "end": 6.0, "speed": 1.12}]}
        shots = [
            {"shot_id": "shot-001", "start": 0.0, "end": 6.0,
             "anchor_time": 5.8, "speed_ramp": ramp,
             "game_audio": {"mode": "process_loopback",
                            "segment_source": str(seg1)}},
            {"shot_id": "shot-002", "start": 20.0, "end": 26.0,
             "anchor_time": 23.0, "speed_ramp": ramp,
             "game_audio": {"mode": "process_loopback",
                            "segment_source": str(seg2)}},
        ]
        slot = 6.0 / 1.12
        samples, diag = self.build(
            shots, [("a.mp4", slot), ("b.mp4", slot)])
        peak = max(abs(v) for v in samples)
        kill2_out = slot + 3.0 / 1.12  # cut transition: no overlap
        onset = envelope_onset(samples, kill2_out - 0.4,
                               kill2_out + 0.4, 0.25 * peak)
        self.assertIsNotNone(onset)
        err_ms = abs(onset - kill2_out) * 1000
        print(f"\n[fix189] shot2 kill anchor err={err_ms:.1f}ms")
        self.assertLessEqual(err_ms, 20.0)
        # silence from shot1 slot end to shot2 window start
        self.assertLess(
            rms(samples, slot + 0.02, kill2_out - 0.35),
            0.01 * peak)


class Planner(unittest.TestCase):
    def test_group_kills_partition_keeps_both_anchors(self):
        shot = {"start": 0.0, "anchor_time": 3.0,
                "group_kill_times": [3.0, 3.8]}
        segs = [{"start": 0.0, "end": 6.0, "speed": 0.55}]
        windows, info = oc._anchored_game_windows(
            shot, 6.0, 6.0 / 0.55, segs)
        self.assertIsNone(info["fallback"])
        kills = [w for w in windows if w["kind"] == "kill"]
        self.assertEqual(len(kills), 2)
        for w, src in zip(kills, (3.0, 3.8)):
            self.assertAlmostEqual(w["anchor_out"], src / 0.55,
                                   delta=0.002)
            self.assertAlmostEqual(
                w["out_end"] - w["out_start"],
                w["src_end"] - w["src_start"], delta=0.002)
        self.assertLessEqual(kills[0]["out_end"],
                             kills[1]["out_start"] + 0.001)

    def test_window_clamps_to_slot_without_moving_anchor(self):
        shot = {"start": 0.0, "anchor_time": 5.8}
        segs = [{"start": 0.0, "end": 6.0, "speed": 1.12}]
        slot = 6.0 / 1.12
        windows, info = oc._anchored_game_windows(
            shot, 6.0, slot, segs)
        self.assertIsNone(info["fallback"])
        w = windows[0]
        self.assertLessEqual(w["out_end"], slot + 0.001)
        self.assertAlmostEqual(w["anchor_out"], 5.8 / 1.12,
                               delta=0.002)
        self.assertAlmostEqual(w["out_start"],
                               w["anchor_out"] - 0.25, delta=0.002)

    def test_1x_shot_passes_through(self):
        shot = {"start": 0.0, "anchor_time": 3.0}
        segs = [{"start": 0.0, "end": 6.0, "speed": 1.0}]
        windows, _ = oc._anchored_game_windows(shot, 6.0, 6.0, segs)
        self.assertEqual(windows[0]["kind"], "passthrough_1x")
        self.assertEqual(windows[0]["src_end"], 6.0)

    def test_no_measured_cast_no_skill_window(self):
        shot = {"start": 0.0, "anchor_time": 4.0, "skillshot": True}
        segs = [{"start": 0.0, "end": 6.5, "speed": 0.55}]
        windows, _ = oc._anchored_game_windows(
            shot, 6.5, 6.5 / 0.55, segs)
        self.assertEqual([w["kind"] for w in windows], ["kill"])

    def test_cache_key_tracks_anchor_and_mode(self):
        shot = {"start": 0.0, "anchor_time": 3.0,
                "speed_ramp": {"segments": []}}
        k1 = oc._game_track_cache_key([shot], [("x", 6.0)], [])
        shot2 = dict(shot, anchor_time=3.5)
        k2 = oc._game_track_cache_key([shot2], [("x", 6.0)], [])
        self.assertNotEqual(k1, k2)

    def test_anchored_graph_has_no_tempo_processing(self):
        windows, _ = oc._anchored_game_windows(
            {"start": 0.0, "anchor_time": 3.0}, 6.0, 5.0,
            [{"start": 0.0, "end": 6.0, "speed": 0.55}])
        fc = oc._anchored_window_graph(windows, 5.0)
        self.assertNotIn("atempo", fc)
        self.assertNotIn("asetrate", fc)

    def test_env_switch(self):
        old = os.environ.get("MONTAGE_GAME_AUDIO_ANCHORED")
        try:
            os.environ["MONTAGE_GAME_AUDIO_ANCHORED"] = "0"
            self.assertFalse(oc._game_audio_anchored_enabled())
            os.environ["MONTAGE_GAME_AUDIO_ANCHORED"] = "1"
            self.assertTrue(oc._game_audio_anchored_enabled())
        finally:
            if old is None:
                os.environ.pop("MONTAGE_GAME_AUDIO_ANCHORED", None)
            else:
                os.environ["MONTAGE_GAME_AUDIO_ANCHORED"] = old

    def test_planner_invariants_fuzz(self):
        rng = random.Random(189)
        for _ in range(300):
            src = rng.uniform(3.0, 9.0)
            kill = rng.uniform(0.5, src - 0.5)
            shot = {"start": 50.0, "anchor_time": 50.0 + kill}
            if rng.random() < 0.5:
                shot["group_kill_times"] = [
                    50.0 + kill,
                    50.0 + min(src - 0.2,
                               kill + rng.uniform(0.2, 2.0))]
            if rng.random() < 0.5:
                shot["skill_cast_time"] = 50.0 + max(
                    0.0, kill - rng.uniform(0.4, 2.5))
            cut = rng.uniform(0.5, src - 0.5)
            segs = [
                {"start": 0.0, "end": cut,
                 "speed": rng.uniform(0.5, 1.12)},
                {"start": cut, "end": src,
                 "speed": rng.uniform(0.5, 1.12)}]
            slot = sum((g["end"] - g["start"]) / g["speed"]
                       for g in segs)
            windows, info = oc._anchored_game_windows(
                shot, src, slot, segs)
            if not windows:
                continue
            prev_end = 0.0
            for w in windows:
                self.assertGreaterEqual(w["out_start"],
                                        prev_end - 0.001)
                self.assertGreaterEqual(w["out_start"], 0.0)
                self.assertLessEqual(w["out_end"], slot + 0.001)
                self.assertAlmostEqual(
                    w["out_end"] - w["out_start"],
                    w["src_end"] - w["src_start"], delta=0.002)
                if w["anchor_out"] is not None:
                    self.assertLessEqual(w["out_start"],
                                         w["anchor_out"] + 0.001)
                    self.assertGreaterEqual(w["out_end"],
                                            w["anchor_out"] - 0.001)
                prev_end = w["out_end"]


if __name__ == "__main__":
    unittest.main()
