"""fix62: mandatory flicker gate, FX off.

fix63 replaced fix62 sparse smoothStep keys with quasi-dense
linear keys (0.10-0.25s); the sparse tests below were
rewritten to that spec (sparse helper deleted)."""
import pathlib
import unittest

from montage_studio.camera_diagnostics import analyze_frame_flicker
from montage_studio.render_fx import modest_fx_values
from montage_studio.sequence_capture import (
    KEY_BLEND, _quasi_dense_key_indices)

ROOT = pathlib.Path(__file__).resolve().parent.parent


def dense_curve(n=221, seconds=3.67):
    times = [seconds * i / (n - 1) for i in range(n)]
    positions = [(300.0 * t, 900.0, 1100.0 + 40.0 * t)
                 for t in times]
    rotations = [{"x": 10.0 + 2.0 * t, "y": 44.0, "z": 0.0}
                 for t in times]
    return times, positions, rotations


class Fix63QuasiDense(unittest.TestCase):
    # fix62 sparse keys (gaps to 0.75s, smoothStep) were
    # deleted in fix63: smoothStep eased velocity to zero at
    # every key and sparse gaps could not track the subject.
    def test_quasi_dense_keys_bounded_gaps(self):
        times, _positions, _rotations = dense_curve()
        idx, stats = _quasi_dense_key_indices(
            times, kill_times=[2.0])
        self.assertEqual(idx[0], 0)
        self.assertEqual(idx[-1], len(times) - 1)
        gaps = [times[b] - times[a]
                for a, b in zip(idx, idx[1:])]
        self.assertGreaterEqual(min(gaps), 0.10 - 1e-9)
        self.assertLessEqual(max(gaps), 0.25 + 1e-9)
        self.assertTrue(0.10 <= stats["mean"] <= 0.25)
        # ~0.15s grid over 3.67s: far denser than sparse,
        # far sparser than the 60Hz dense solve.
        self.assertTrue(18 <= len(idx) <= 32, len(idx))
        self.assertEqual(KEY_BLEND, "linear")

    def test_kill_anchor_key_present(self):
        times, _positions, _rotations = dense_curve()
        idx, _stats = _quasi_dense_key_indices(
            times, kill_times=[2.0])
        key_times = [times[i] for i in idx]
        self.assertTrue(
            any(abs(t - 2.0) < 0.02 for t in key_times),
            key_times)


class Fix62FlickerGate(unittest.TestCase):
    def frames(self, values):
        return [bytes([v]) * 100 for v in values]

    def test_1725_signature_detected(self):
        # 1725: not pure A/B; median diff1 12.5, diff2 larger.
        # Alternating-ish jumps with drift must still trip.
        vals = []
        base = 80
        for i in range(120):
            vals.append(base + (30 if i % 3 == 0 else 0)
                        + (i % 5))
        stats = analyze_frame_flicker(self.frames(vals))
        self.assertTrue(stats["flicker"], stats)

    def test_normal_take_passes(self):
        vals = [80 + i // 10 for i in range(120)]
        stats = analyze_frame_flicker(self.frames(vals))
        self.assertFalse(stats["flicker"], stats)

    def test_gate_wired_and_recorded(self):
        live = (ROOT / "montage_studio/live_capture.py").read_text(
            encoding="utf-8")
        # fix63: one combined QA decode (duplicate/dark/
        # flicker/glitch) gates both game-side and
        # conventional validation via _qa_and_repair_take;
        # single-frame glitches are repaired, never retaken.
        self.assertGreaterEqual(live.count("_qa_and_repair_take("), 3)
        self.assertGreaterEqual(live.count("measure_take_qa("), 2)
        self.assertIn("repair_single_frame_glitches", live)
        self.assertIn("チラつき検出", live)
        diag = (ROOT / "montage_studio/camera_diagnostics.py"
                ).read_text(encoding="utf-8")
        self.assertIn('"flicker_qa": qa.get("flicker_qa")', diag)


class Fix62FxOff(unittest.TestCase):
    def test_dof_fog_sun_off_nearclip_kept(self):
        before = {
            "depthFogEnabled": True, "heightFogEnabled": True,
            "depthOfFieldEnabled": True,
            "sunDirection": {"x": 0.0, "y": 1.0, "z": 0.0},
            "nearClip": 90.0, "farClip": 20000.0,
        }
        values = modest_fx_values(before, extra={
            "depthOfFieldEnabled": False,
            "depthFogEnabled": False,
            "heightFogEnabled": False,
            "sunDirection": None})
        self.assertIs(values["depthOfFieldEnabled"], False)
        self.assertIs(values["depthFogEnabled"], False)
        self.assertNotIn("sunDirection", values)
        self.assertEqual(values["nearClip"], 300.0)


if __name__ == "__main__":
    unittest.main()
