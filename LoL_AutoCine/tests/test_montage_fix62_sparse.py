"""fix62: sparse lolnam keys, mandatory flicker gate, FX off."""
import pathlib
import unittest

from montage_studio.camera_diagnostics import analyze_frame_flicker
from montage_studio.render_fx import modest_fx_values
from montage_studio.sequence_capture import _sparse_key_indices

ROOT = pathlib.Path(__file__).resolve().parent.parent


def dense_curve(n=221, seconds=3.67):
    times = [seconds * i / (n - 1) for i in range(n)]
    positions = [(300.0 * t, 900.0, 1100.0 + 40.0 * t)
                 for t in times]
    rotations = [{"x": 10.0 + 2.0 * t, "y": 44.0, "z": 0.0}
                 for t in times]
    return times, positions, rotations


class Fix62Sparse(unittest.TestCase):
    def test_sparse_keys_few_and_bounded_error(self):
        times, positions, rotations = dense_curve()
        idx, err = _sparse_key_indices(
            times, positions, rotations, kill_times=[2.0])
        self.assertLessEqual(len(idx), 12)
        self.assertEqual(idx[0], 0)
        self.assertEqual(idx[-1], len(times) - 1)
        self.assertLessEqual(err, 120.0)
        gaps = [times[b] - times[a]
                for a, b in zip(idx, idx[1:])]
        self.assertLessEqual(max(gaps), 0.76)

    def test_kill_anchor_keys_present(self):
        times, positions, rotations = dense_curve()
        idx, _ = _sparse_key_indices(
            times, positions, rotations, kill_times=[2.0])
        key_times = [times[i] for i in idx]
        for want in (1.5, 2.0, 2.4):
            self.assertTrue(
                any(abs(t - want) < 0.05 for t in key_times),
                (want, key_times))

    def test_direction_change_adds_keys(self):
        times, positions, rotations = dense_curve()
        bent = [(x, y, z + 400.0 * max(0.0, min(1.0, (t - 1.6) / 0.4)))
                for (x, y, z), t in zip(positions, times)]
        idx, err = _sparse_key_indices(
            times, bent, rotations, kill_times=[2.0])
        self.assertLessEqual(err, 160.0)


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
        # Both game-side and conventional validation gate.
        self.assertGreaterEqual(live.count("measure_frame_flicker("), 2)
        self.assertIn("チラつき検査が測れなかった", live)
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
