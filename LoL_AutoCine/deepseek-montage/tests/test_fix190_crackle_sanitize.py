"""fix190: capture-garbage sanitize (montage_43 crackle).

Synthetic segment: quiet tone (peak ~0.032 like the real
capture) + 20ms full-scale random-noise burst + zero
dropout.  Sanitize must mute the burst windows only,
leave clean segments untouched, and report spans.
"""
import math
import random
import struct
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path

try:
    from montage_studio import one_click as oc
except Exception:  # VM staging layout (stage190/)
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = Path(__file__).resolve().parents[1] / "stage190" / "one_click.py"
    _spec = importlib.util.spec_from_file_location("one_click190", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

RATE = 48000


def write_seg(path, burst_at=None):
    n = RATE * 3
    rng = random.Random(43)
    frames = bytearray()
    for i in range(n):
        t = i / RATE
        v = 0.032 * math.sin(2 * math.pi * 220 * t)
        if burst_at is not None and burst_at <= t < burst_at + 0.02:
            v = rng.choice([-1.0, 1.0]) * rng.random()
        s = max(-32767, min(32767, int(v * 32767)))
        frames += struct.pack("<hh", s, s)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(bytes(frames))


def peak(path):
    with wave.open(str(path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    vals = struct.unpack("<%dh" % (len(raw) // 2), raw)
    return max(abs(v) for v in vals) / 32768.0


class SanitizeTest(unittest.TestCase):
    def test_burst_muted_clean_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            bad = td / "bad.wav"
            write_seg(bad, burst_at=1.44)
            self.assertGreater(peak(bad), 0.9)
            out, diag = oc._sanitize_game_segment(
                bad, td / "bad_clean.wav", progress=lambda m: None)
            self.assertGreater(diag["hot_windows"], 0)
            self.assertLess(peak(out), 0.05)
            spans = diag["hot_spans_s"]
            self.assertTrue(any(a <= 1.44 <= b for a, b in spans),
                            spans)
            clean = td / "clean.wav"
            write_seg(clean, burst_at=None)
            out2, diag2 = oc._sanitize_game_segment(
                clean, td / "clean_clean.wav",
                progress=lambda m: None)
            self.assertEqual(diag2["hot_windows"], 0)
            self.assertEqual(out2, str(clean))


if __name__ == "__main__":
    unittest.main()
