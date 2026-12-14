"""fix63 camera: selection clear + one sequence POST, quasi-dense
linear keys, occupancy bands / distance floors / no ceiling,
FOV 55-60, unit push multipliers, effective distance/occupancy
diagnostics.  Synthetic data only, no real machine."""
import math
import unittest
from types import SimpleNamespace

from montage_studio import camera_solver as solver
from montage_studio.sequence_capture import (
    CAMERA_CURVE_PRESETS, KEY_BLEND, KEY_INTERVAL_MAX_SECONDS,
    KEY_INTERVAL_MIN_SECONDS, SEQUENCE_FOV_MAX_DEG,
    SEQUENCE_FOV_MIN_DEG, SequenceApiProxy,
    _quasi_dense_key_indices, build_sequence_keyframes,
    clear_camera_selection, make_camera_plan,
    restore_camera_selection)


class FakeApi:
    """Records every call in order."""

    def __init__(self, render_state=None, fail_render=False,
                 fail_clear=False):
        self.calls = []
        self.render_state = render_state or {
            "selectionName": "Hero", "cameraMode": "top",
            "cameraAttached": True}
        self.fail_render = fail_render
        self.fail_clear = fail_clear

    def render(self):
        self.calls.append(("render",))
        if self.fail_render:
            raise RuntimeError("render down")
        return dict(self.render_state)

    def set_render(self, **kw):
        self.calls.append(("set_render", dict(kw)))
        if self.fail_clear and kw.get("selectionName") == "":
            raise RuntimeError("clear refused")
        return {"ok": True}

    def set_playback(self, **kw):
        self.calls.append(("set_playback", dict(kw)))
        return {"ok": True}

    def post(self, path, body):
        self.calls.append(("post", path, body))
        return {"ok": True}

    def posts(self):
        return [c for c in self.calls if c[0] == "post"]

    def renders_written(self):
        return [c[1] for c in self.calls if c[0] == "set_render"]


class ClearSelectionTests(unittest.TestCase):
    def test_clear_writes_detached_fps_and_saves_previous(self):
        api = FakeApi()
        saved = clear_camera_selection(api)
        self.assertEqual(saved, {"selectionName": "Hero",
                                 "cameraMode": "top",
                                 "cameraAttached": True})
        self.assertEqual(api.renders_written(), [{
            "selectionName": "", "cameraAttached": False,
            "cameraMode": "fps"}])

    def test_restore_round_trip(self):
        api = FakeApi()
        saved = clear_camera_selection(api)
        self.assertTrue(restore_camera_selection(api, saved))
        self.assertEqual(api.renders_written()[-1], {
            "selectionName": "Hero", "cameraMode": "top",
            "cameraAttached": True})

    def test_restore_noop_without_saved_selection(self):
        api = FakeApi()
        self.assertFalse(restore_camera_selection(api, None))
        self.assertFalse(restore_camera_selection(
            api, {"selectionName": ""}))
        self.assertEqual(api.renders_written(), [])

    def test_clear_still_writes_when_render_read_fails(self):
        api = FakeApi(fail_render=True)
        self.assertIsNone(clear_camera_selection(api))
        self.assertEqual(api.renders_written()[0]["selectionName"],
                         "")

    def test_clear_failure_propagates(self):
        # Filming with a known-competing camera is worse than
        # falling back: the clear error must not be swallowed.
        api = FakeApi(fail_clear=True)
        with self.assertRaises(RuntimeError):
            clear_camera_selection(api)


class ProxyOnePostTests(unittest.TestCase):
    SEQ = {"cameraPosition": [{"time": 0.0}]}

    def test_baseline_pose_writes_pass_before_playing(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api, self.SEQ)
        proxy.set_render(selectionName="Hero", cameraMode="top")
        self.assertEqual(api.posts(), [])
        self.assertEqual(proxy.sequence_posts, 0)
        self.assertEqual(len(api.renders_written()), 1)

    def test_first_playing_pose_clears_then_posts_exactly_once(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api, self.SEQ)
        proxy.set_playback(paused=False, speed=1.0)
        proxy.set_render(cameraRotation={"x": 1.0},
                         selectionName="Hero")
        proxy.set_render(cameraRotation={"x": 2.0})
        proxy.set_render(fieldOfView=55.0, cameraMode="top")
        self.assertEqual(proxy.sequence_posts, 1)
        self.assertEqual(api.posts(),
                         [("post", "/replay/sequence", self.SEQ)])
        # Order: selection clear write BEFORE the sequence POST.
        kinds = [c[0] for c in api.calls]
        clear_at = next(
            i for i, c in enumerate(api.calls)
            if c[0] == "set_render"
            and c[1].get("selectionName") == "")
        post_at = kinds.index("post")
        self.assertLess(clear_at, post_at)
        # No pose write reached the real api after the post:
        # the only set_render is the clear itself.
        self.assertEqual(len(api.renders_written()), 1)
        self.assertTrue(proxy.sequence_active)
        self.assertGreaterEqual(proxy.suppressed_writes, 3)

    def test_pause_resume_never_clears_or_reposts(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api, self.SEQ)
        proxy.set_playback(paused=False)
        proxy.set_render(cameraRotation={"x": 1.0})
        self.assertEqual(proxy.sequence_posts, 1)
        for _ in range(3):
            proxy.set_playback(paused=True)
            # Pose writes while paused are still suppressed,
            # HUD writes still pass, sequence stays posted.
            self.assertIsNone(
                proxy.set_render(cameraRotation={"x": 9.0}))
            proxy.set_render(interfaceAll=True)
            proxy.set_playback(paused=False)
            proxy.set_render(cameraRotation={"x": 3.0})
        self.assertEqual(proxy.sequence_posts, 1)
        self.assertEqual(len(api.posts()), 1)
        self.assertTrue(proxy.sequence_active)
        # No {} clear POST anywhere mid-shot.
        self.assertNotIn(("post", "/replay/sequence", {}),
                         api.posts())

    def test_non_pose_keys_pass_after_post(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api, self.SEQ)
        proxy.set_playback(paused=False)
        proxy.set_render(cameraRotation={"x": 1.0},
                         interfaceAll=True)
        written = api.renders_written()
        self.assertIn({"interfaceAll": True}, written)

    def test_clear_sequence_and_restore_selection(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api, self.SEQ)
        proxy.set_playback(paused=False)
        proxy.set_render(cameraRotation={"x": 1.0})
        proxy.post("/replay/sequence", {})
        self.assertFalse(proxy.sequence_active)
        self.assertTrue(proxy.restore_selection())
        self.assertEqual(api.renders_written()[-1], {
            "selectionName": "Hero", "cameraMode": "top",
            "cameraAttached": True})


class FakePlan:
    def __init__(self, offset=(0.0, 800.0, -600.0), fov=57.5):
        self._offset = offset
        self._fov = fov

    def offset_at(self, t):
        return self._offset

    def rotation_at(self, t):
        return {"x": 0.0, "y": 45.0, "z": 0.0}

    def fov_at(self, t):
        return self._fov


SAMPLES = [(100.0, (0.0, 0.0, 0.0)),
           (103.0, (600.0, 0.0, -300.0))]


class QuasiDenseKeyTests(unittest.TestCase):
    def test_grid_gaps_inside_band_and_kill_anchor_kept(self):
        times = [i / 60.0 for i in range(181)]  # 0..3s dense
        idx, stats = _quasi_dense_key_indices(
            times, kill_times=[1.53])
        self.assertEqual(idx[0], 0)
        self.assertEqual(idx[-1], 180)
        gaps = [times[b] - times[a]
                for a, b in zip(idx, idx[1:])]
        self.assertLessEqual(max(gaps),
                             KEY_INTERVAL_MAX_SECONDS + 1e-9)
        self.assertGreaterEqual(
            min(gaps), KEY_INTERVAL_MIN_SECONDS - 1e-9)
        self.assertTrue(0.10 <= stats["mean"] <= 0.25)
        # Nearest dense key to the kill is mandatory.
        kill_idx = min(range(len(times)),
                       key=lambda i: abs(times[i] - 1.53))
        self.assertIn(kill_idx, idx)
        # Quasi-dense: far fewer than 60Hz, far more than sparse.
        self.assertTrue(10 <= len(idx) <= 30, len(idx))

    def test_short_input_keeps_everything(self):
        idx, stats = _quasi_dense_key_indices([0.0, 0.1, 0.2])
        self.assertEqual(idx, [0, 1, 2])
        self.assertIsNone(stats["mean"])

    def test_build_all_channels_linear(self):
        diag = {}
        seq = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 103.0,
            kill_times=[101.5], diagnostics=diag)
        for channel in ("cameraPosition", "cameraRotation",
                        "fieldOfView", "playbackSpeed"):
            self.assertTrue(seq[channel], channel)
            self.assertEqual(
                {k["blend"] for k in seq[channel]}, {"linear"},
                channel)
        self.assertEqual(KEY_BLEND, "linear")
        self.assertEqual(diag["key_mode"],
                         "quasi_dense_linear_fix63")
        self.assertEqual(diag["key_blend"], "linear")
        gaps = [b - a for a, b in zip(diag["key_times"],
                                      diag["key_times"][1:])]
        self.assertLessEqual(max(gaps), 0.25 + 0.002)
        self.assertGreaterEqual(min(gaps), 0.10 - 0.002)
        self.assertEqual(diag["key_count"],
                         len(seq["cameraPosition"]))
        self.assertLess(diag["key_count"],
                        diag["dense_key_count"] // 4)

    def test_fov_clamped_into_55_60_band(self):
        for plan_fov, want in ((40.0, SEQUENCE_FOV_MIN_DEG),
                               (70.0, SEQUENCE_FOV_MAX_DEG),
                               (57.5, 57.5)):
            seq = build_sequence_keyframes(
                SAMPLES, FakePlan(fov=plan_fov), 100.0, 102.0)
            values = [k["value"] for k in seq["fieldOfView"]]
            self.assertTrue(all(
                SEQUENCE_FOV_MIN_DEG <= v <= SEQUENCE_FOV_MAX_DEG
                for v in values), (plan_fov, values))
            self.assertAlmostEqual(values[len(values) // 2], want,
                                   places=3)

    def test_diagnostics_carry_effective_distance_occupancy(self):
        diag = {}
        build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 103.0,
            kill_times=[101.5], diagnostics=diag)
        for prefix in ("effective_distance",
                       "effective_occupancy"):
            self.assertLessEqual(diag[prefix + "_min"],
                                 diag[prefix + "_mean"])
            self.assertLessEqual(diag[prefix + "_mean"],
                                 diag[prefix + "_max"])
        self.assertGreater(diag["effective_distance_kill"], 0)
        self.assertTrue(0 < diag["kill_occupancy"] < 0.30)
        self.assertEqual(diag["distance_ceiling"], None)
        self.assertEqual(diag["occupancy_normal"], [0.08, 0.14])
        self.assertEqual(diag["occupancy_kill"], [0.12, 0.20])


class UnitMultiplierTests(unittest.TestCase):
    def test_presets_carry_smoothing_only(self):
        for name, preset in CAMERA_CURVE_PRESETS.items():
            self.assertEqual(
                set(preset),
                {"label_ja", "target_sigma", "position_sigma",
                 "rotation_sigma", "fov_sigma"}, name)

    def test_push_in_preset_does_not_pull_camera_closer(self):
        standard = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 103.0, preset="standard")
        push = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 103.0, preset="push_in")
        self.assertEqual(
            [k["value"] for k in standard["cameraPosition"]],
            [k["value"] for k in push["cameraPosition"]])

    def _template(self, **over):
        base = dict(style="cinema", intensity=0.7,
                    motion_arc=0.0, motion_dolly=0.0,
                    motion_profile="cinematic", third_dist=1400.0,
                    third_elev=45.0, third_yaw=0.0,
                    dist_scale=0.8, scene_keyframes=(),
                    smart_composition=False)
        base.update(over)
        return SimpleNamespace(**base)

    def test_make_camera_plan_unit_scale_no_fov_bonus(self):
        player = SimpleNamespace(team="ORDER")
        kills = [SimpleNamespace(time=101.5)]
        plan = make_camera_plan(self._template(), player, kills,
                                100.0, 103.0)
        self.assertEqual(plan.dist_scale, 1.0)
        self.assertEqual(plan.fov_bonus, 0.0)

    def test_directional_distance_factors_dropped(self):
        player = SimpleNamespace(team="ORDER")
        kills = [SimpleNamespace(time=101.5)]
        plain = make_camera_plan(self._template(), player, kills,
                                 100.0, 103.0)
        directional = make_camera_plan(
            self._template(dist_start=0.5, dist_end=0.6),
            player, kills, 100.0, 103.0)
        for t in (100.0, 101.5, 103.0):
            self.assertEqual(plain.offset_at(t),
                             directional.offset_at(t), t)


def solve(dist, kill_times=None, fov=57.5, framing=None,
          seconds=3.0):
    n = int(seconds * 60) + 1
    times = [i / 60.0 for i in range(n)]
    targets = [(0.0, 0.0, 0.0)] * n
    offsets = [(0.0, dist / math.sqrt(2), -dist / math.sqrt(2))] * n
    return solver.solve_camera(
        times, targets, list(targets), offsets, [fov] * n,
        kill_times=kill_times, framing_points=framing,
        yaw_offset_deg=0.0)


class SolverBandTests(unittest.TestCase):
    def test_band_and_floor_constants(self):
        self.assertEqual(solver.OCCUPANCY_NORMAL, (0.08, 0.14))
        self.assertEqual(solver.OCCUPANCY_KILL, (0.12, 0.20))
        self.assertEqual(solver.ABSOLUTE_DISTANCE_FLOOR, 700.0)
        self.assertEqual(solver.KILL_DISTANCE_FLOOR, 800.0)
        self.assertEqual(
            solver.REPLAYONLY_KILL_DISTANCE_FLOOR, 800.0)

    def test_too_close_normal_pushed_to_band_top(self):
        _o, _r, rows, diag = solve(400.0)
        want_min = solver.occupancy_distance(0.14, 57.5)
        for row in rows:
            self.assertGreaterEqual(row["distance"],
                                    want_min - 1.0)
            self.assertLessEqual(row["occupancy"], 0.14 + 0.001)
            self.assertGreaterEqual(row["distance"], 700.0)
        self.assertEqual(diag["solver"], "spherical_fix63")
        self.assertIsNone(diag["distance_ceiling"])

    def test_kill_distance_floor_and_band(self):
        _o, _r, rows, _d = solve(400.0, kill_times=[1.5])
        kill_rows = [r for r in rows if r["kill_weight"] > 0.5]
        self.assertTrue(kill_rows)
        for row in kill_rows:
            self.assertGreaterEqual(row["distance"], 800.0)
            self.assertLessEqual(row["occupancy"], 0.20 + 0.001)

    def test_no_ceiling_far_desired_stays_far(self):
        # fix62's ceiling dragged this back in; fix63 accepts
        # below-band occupancy when the plan/framing asks far.
        _o, _r, rows, diag = solve(4000.0)
        self.assertGreater(min(r["distance"] for r in rows),
                           3000.0)
        self.assertLess(diag["effective_occupancy"]["max"], 0.08)
        gate = solver.camera_qa_gate(rows)
        self.assertFalse(
            [v for v in gate["violations"]
             if v["check"] == "occupancy"], gate)

    def test_framing_pullback_beats_occupancy_band(self):
        n = 181
        framing = [[(0.0, 0.0, 0.0), (2500.0, 0.0, 0.0)]] * n
        _o, _r, rows, diag = solve(1000.0, framing=framing)
        self.assertGreater(
            diag["framing_required_distance_max"], 1500.0)
        self.assertGreater(min(r["distance"] for r in rows),
                           1500.0)

    def test_qa_gate_occupancy_upper_bound_only(self):
        def row(occ, weight=0.0):
            return {"time": 0.0, "pitch_deg": 45.0,
                    "occupancy": occ, "centre_offset": 0.0,
                    "kill_weight": weight,
                    "velocity_change": 0.0,
                    "angular_velocity_deg_s": 0.0,
                    "yaw_deg": 0.0, "distance": 1000.0}
        self.assertTrue(
            solver.camera_qa_gate([row(0.05)])["passed"])
        self.assertTrue(
            solver.camera_qa_gate([row(0.19, 1.0)])["passed"])
        self.assertFalse(
            solver.camera_qa_gate([row(0.30)])["passed"])
        self.assertFalse(
            solver.camera_qa_gate([row(0.25, 1.0)])["passed"])


if __name__ == "__main__":
    unittest.main()
