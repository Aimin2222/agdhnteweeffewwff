"""fix41: remaining lolnam-analysis items.

- Particles: render boolean on/off (safe-side default),
  per-name control unsupported (no render field).
- Skybox rotation/radius/offset + near/far clip: modest
  repairs by default, range-checked explicit extra, restore.
- Camera curve presets （滑らか/寄り強め/余韻長め/標準） with
  auto-judgment from tier/finale/multi-kill/energy.
- Game-side recording (/replay/recording): env-gated OFF by
  default building block; switching blockers documented.
Synthetic data only.
"""
import unittest

from core.replay_api import ReplayAPI, ReplayApiError
from montage_studio import game_recording, render_fx
from montage_studio.sequence_capture import (
    CAMERA_CURVE_PRESETS, build_sequence_keyframes,
    choose_camera_curve_preset)


class FakeApi:
    def __init__(self, before=None, fail_after=None,
                 ignore_writes=False):
        self.state = {
            "depthFogEnabled": False, "depthFogIntensity": 0.0,
            "particles": True,
            "simulateAllParticlesWhileOffScreen": False,
            "nearClip": 10.0, "farClip": 100000.0,
            "skyboxPath": "", "skyboxRotation": 0.0,
            "skyboxRadius": 100.0, "skyboxOffset": 0.0,
        }
        if before:
            self.state.update(before)
        self.writes = []
        self.fail_after = fail_after
        self.ignore_writes = ignore_writes

    def render(self):
        return dict(self.state)

    def set_render(self, **values):
        if self.fail_after is not None \
                and len(self.writes) >= self.fail_after:
            raise RuntimeError("write failed")
        self.writes.append(dict(values))
        if not self.ignore_writes:
            self.state.update(values)


class ParticleTests(unittest.TestCase):
    def setUp(self):
        render_fx.clear_pending_restore()

    def tearDown(self):
        render_fx.clear_pending_restore()

    def test_default_forces_on_only_when_reported_off(self):
        values = render_fx.modest_fx_values({"particles": False})
        self.assertEqual(values["particles"], True)
        values = render_fx.modest_fx_values({"particles": True})
        self.assertNotIn("particles", values)
        # Not reported -> never guessed.
        values = render_fx.modest_fx_values(
            {"depthFogEnabled": False})
        self.assertNotIn("particles", values)
        # Non-bool report -> untouched.
        values = render_fx.modest_fx_values({"particles": "yes"})
        self.assertNotIn("particles", values)

    def test_explicit_hide_and_restore(self):
        api = FakeApi()
        session = render_fx.RenderFxSession(
            api, particles=False).apply()
        self.assertEqual(session.diagnostics["status"], "applied")
        self.assertFalse(api.state["particles"])
        self.assertEqual(
            session.diagnostics["particle_name_control"],
            "unsupported_no_render_field")
        session.restore()
        self.assertTrue(api.state["particles"])

    def test_hide_readback_mismatch_disables_and_restores(self):
        api = FakeApi(ignore_writes=True)
        session = render_fx.RenderFxSession(
            api, particles=False).apply()
        self.assertEqual(session.diagnostics["status"], "disabled")
        self.assertIn("読み戻し", session.diagnostics["reason"])

    def test_simulate_offscreen_extra_only(self):
        values = render_fx.modest_fx_values(
            {"simulateAllParticlesWhileOffScreen": False})
        self.assertNotIn("simulateAllParticlesWhileOffScreen",
                         values)
        values = render_fx.modest_fx_values(
            {"simulateAllParticlesWhileOffScreen": False},
            extra={"simulateAllParticlesWhileOffScreen": True})
        self.assertTrue(values["simulateAllParticlesWhileOffScreen"])
        # Wrong type dropped.
        values = render_fx.modest_fx_values(
            {"simulateAllParticlesWhileOffScreen": False},
            extra={"simulateAllParticlesWhileOffScreen": 1})
        self.assertNotIn("simulateAllParticlesWhileOffScreen",
                         values)

    def test_replay_api_validates_particle_bools(self):
        api = ReplayAPI()
        api.posts = []
        api.post = lambda path, body: api.posts.append((path, body))
        api.set_render(particles=False,
                       simulateAllParticlesWhileOffScreen=True)
        with self.assertRaises(ReplayApiError):
            api.set_render(particles="off")
        api.get = lambda path: {"particles": None,
                                "nearClip": 10.0}
        state = api.render()
        self.assertNotIn("particles", state)


class SkyboxClipTests(unittest.TestCase):
    def setUp(self):
        render_fx.clear_pending_restore()

    def tearDown(self):
        render_fx.clear_pending_restore()

    def test_modest_repairs_only(self):
        values = render_fx.modest_fx_values({
            "nearClip": 10.0, "farClip": 1000.0,
            "skyboxRadius": 0.0, "skyboxRotation": 30.0,
            "skyboxOffset": 5.0, "skyboxPath": ""})
        self.assertEqual(values["nearClip"], 300.0)  # fix59 object-erase
        self.assertEqual(values["farClip"], 6000.0)
        self.assertEqual(values["skyboxRadius"], 100.0)
        # Rotation/offset/path untouched by default.
        self.assertNotIn("skyboxRotation", values)
        self.assertNotIn("skyboxOffset", values)
        self.assertNotIn("skyboxPath", values)

    def test_healthy_values_untouched(self):
        values = render_fx.modest_fx_values({
            "nearClip": 400.0, "farClip": 100000.0,  # fix59: healthy is above 300
            "skyboxRadius": 100.0})
        self.assertEqual(values, {})

    def test_unreported_fields_never_sent(self):
        values = render_fx.modest_fx_values(
            {"depthFogEnabled": False},
            extra={"nearClip": 60.0, "skyboxRotation": 90.0})
        self.assertNotIn("nearClip", values)
        self.assertNotIn("skyboxRotation", values)

    def test_extra_range_checked(self):
        before = {"nearClip": 10.0, "farClip": 100000.0,
                  "skyboxRotation": 0.0, "skyboxOffset": 0.0,
                  "skyboxRadius": 100.0}
        values = render_fx.modest_fx_values(before, extra={
            "skyboxRotation": -45.0, "skyboxOffset": -20.0,
            "skyboxRadius": 250.0})
        self.assertEqual(values["skyboxRotation"], -45.0)
        self.assertEqual(values["skyboxOffset"], -20.0)
        self.assertEqual(values["skyboxRadius"], 250.0)
        for bad in ({"skyboxRotation": 720.0},
                    {"skyboxOffset": 5000.0},
                    {"skyboxRadius": 0.0},
                    {"nearClip": 900.0},   # would clip subject
                    {"nearClip": -1.0},
                    {"farClip": 0.0}):
            values = render_fx.modest_fx_values(before, extra=bad)
            key = next(iter(bad))
            self.assertNotEqual(values.get(key), bad[key], bad)

    def test_near_beyond_far_dropped(self):
        values = render_fx.modest_fx_values(
            {"nearClip": 10.0, "farClip": 100.0},
            extra={"nearClip": 200.0, "farClip": 150.0})
        self.assertNotIn("nearClip", values)
        self.assertNotIn("farClip", values)

    def test_session_restores_clip_and_skybox(self):
        api = FakeApi(before={"nearClip": 10.0,
                              "skyboxRadius": 0.0})
        session = render_fx.RenderFxSession(api).apply()
        self.assertEqual(api.state["nearClip"], 300.0)  # fix59
        self.assertEqual(api.state["skyboxRadius"], 100.0)
        session.restore()
        self.assertEqual(api.state["nearClip"], 10.0)
        self.assertEqual(api.state["skyboxRadius"], 0.0)


class FakePlan:
    def offset_at(self, t):
        return (1000.0, 500.0, 0.0)

    def rotation_at(self, t):
        return {"x": 0.0, "y": 10.0, "z": 0.0}

    def fov_at(self, t):
        return 50.0 + 10.0 * (t - 100.0) / 2.0


SAMPLES = [(100.0, (0.0, 0.0, 0.0)),
           (101.0, (100.0, 0.0, 0.0)),
           (102.0, (200.0, 0.0, 0.0))]


def _distances(seq):
    out = []
    for key in seq["cameraPosition"]:
        t = key["time"]
        target_x = 100.0 * (t - 100.0)
        v = key["value"]
        out.append(((v["x"] - target_x) ** 2 + v["y"] ** 2
                    + v["z"] ** 2) ** 0.5)
    return out


class CameraPresetTests(unittest.TestCase):
    def test_choose_auto_judgment(self):
        self.assertEqual(
            choose_camera_curve_preset(finale=True), "linger")
        self.assertEqual(
            choose_camera_curve_preset(finale=True, tier="hot"),
            "linger")
        self.assertEqual(
            choose_camera_curve_preset(tier="hot"), "push_in")
        self.assertEqual(
            choose_camera_curve_preset(multi_kill=True), "push_in")
        self.assertEqual(
            choose_camera_curve_preset(kill_count=3), "push_in")
        self.assertEqual(
            choose_camera_curve_preset(energy=0.9), "push_in")
        self.assertEqual(
            choose_camera_curve_preset(tier="quiet"), "smooth")
        self.assertEqual(
            choose_camera_curve_preset(energy=0.1), "smooth")
        self.assertEqual(choose_camera_curve_preset(), "standard")
        self.assertEqual(
            choose_camera_curve_preset(tier="medium",
                                       kill_count=1),
            "standard")
        self.assertEqual(
            choose_camera_curve_preset(tier="bogus",
                                       energy="x"),
            "standard")

    def test_standard_is_pre_fix41_shape(self):
        plain = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1)
        standard = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="standard")
        self.assertEqual(plain, standard)
        # fix63: presets carry smoothing only -- no distance
        # or FOV shaping multipliers anywhere.
        for preset in CAMERA_CURVE_PRESETS.values():
            self.assertNotIn("dist_end", preset)
            self.assertNotIn("fov_end", preset)

    def test_push_in_no_longer_closes_distance(self):
        # fix63: stacked push multipliers (0.88x distance,
        # 1.25x FOV) were a root cause of the too-close
        # framing; push_in is now lighter FOV smoothing only
        # and distance is decided once by the solver band.
        seq = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="push_in")
        standard = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="standard")
        # Distance tracks standard within 1% (smoothing sigma
        # differs slightly; no 0.88x closing multiplier).
        for got, want in zip(_distances(seq),
                             _distances(standard)):
            self.assertAlmostEqual(got, want, delta=want * 0.01)
        fovs = [k["value"] for k in seq["fieldOfView"]]
        # Plan FOV 50->60 clamped into the 55-60 band.
        self.assertTrue(all(55.0 <= v <= 60.0 for v in fovs))
        self.assertLessEqual(fovs[-1] - fovs[0], 5.0)

    def test_linger_damps_fov_without_distance_shaping(self):
        # fix63: linger is stronger smoothing only; it no
        # longer pulls the camera back (dist_end removed) --
        # distance tracks standard, FOV ramp is damped more.
        seq = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="linger")
        standard = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="standard")
        distances = _distances(seq)
        self.assertAlmostEqual(
            distances[-1], _distances(standard)[-1],
            delta=distances[0] * 0.05)
        self.assertNotIn("dist_end",
                         CAMERA_CURVE_PRESETS["linger"])
        fovs = [k["value"] for k in seq["fieldOfView"]]
        std_fovs = [k["value"] for k in standard["fieldOfView"]]
        # Endpoints clamp to the same 55-60 band, so the
        # damped ramp spans no more than standard.
        self.assertLessEqual(fovs[-1] - fovs[0],
                             std_fovs[-1] - std_fovs[0] + 1e-9)
        self.assertEqual(
            CAMERA_CURVE_PRESETS["linger"]["target_sigma"], 0.35)  # fix61

    def test_smooth_keeps_distance(self):
        # fix63: smoothing-only preset; end distance tracks
        # the standard preset, no extra dolly.
        seq = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="smooth")
        standard = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="standard")
        distances = _distances(seq)
        self.assertAlmostEqual(distances[-1],
                               _distances(standard)[-1],
                               delta=distances[0] * 0.02)
        self.assertNotIn("dist_end",
                         CAMERA_CURVE_PRESETS["smooth"])

    def test_unknown_preset_rejected(self):
        with self.assertRaises(ValueError):
            build_sequence_keyframes(
                SAMPLES, FakePlan(), 100.0, 102.0,
                preset="whip")

    def test_explicit_smooth_sigma_wins_over_preset(self):
        a = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="linger", smooth_sigma=0.11)
        b = build_sequence_keyframes(
            SAMPLES, FakePlan(), 100.0, 102.0, step=0.1,
            preset="linger")
        self.assertNotEqual(
            [k["value"] for k in a["cameraPosition"]],
            [k["value"] for k in b["cameraPosition"]])


class FakeRecordingApi:
    def __init__(self, previous=None, fail_post=False):
        self.previous = previous or {"recording": False,
                                     "codec": "webm"}
        self.posts = []
        self.fail_post = fail_post

    def get(self, path):
        assert path == "/replay/recording"
        return dict(self.previous)

    def post(self, path, body):
        assert path == "/replay/recording"
        if self.fail_post:
            raise RuntimeError("post failed")
        self.posts.append(dict(body))


class GameRecordingTests(unittest.TestCase):
    def test_env_default_on(self):
        # fix51: game-side recording is the primary filming
        # path (lolnam方式); only explicit 0/false/off/no
        # disables it.
        self.assertTrue(game_recording.game_recording_enabled({}))
        self.assertFalse(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": "0"}))
        self.assertFalse(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": " OFF "}))
        self.assertTrue(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": "maybe"}))
        self.assertTrue(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": " 1 "}))
        self.assertTrue(game_recording.game_recording_enabled(
            {"MONTAGE_GAME_RECORDING": "ON"}))

    def test_disabled_session_sends_nothing(self):
        api = FakeRecordingApi()
        session = game_recording.GameRecordingSession(
            api, env={"MONTAGE_GAME_RECORDING": "0"})
        self.assertFalse(session.start("out.webm", 10.0, 20.0))
        self.assertTrue(session.stop())
        self.assertEqual(api.posts, [])
        self.assertEqual(session.diagnostics["status"],
                         "disabled_by_env")
        self.assertIn("本命",
                      session.diagnostics["blockers_ja"])

    def test_request_validation(self):
        request = game_recording.build_recording_request(
            "out.webm", 10.0, 20.0)
        self.assertTrue(request["recording"])
        self.assertTrue(request["enforceFrameRate"])
        self.assertEqual(request["framesPerSecond"], 60.0)
        for kwargs in ({"codec": "mp4"}, {"fps": 0},
                       {"width": 0}, {"replay_speed": 99}):
            with self.assertRaises(ValueError, msg=str(kwargs)):
                game_recording.build_recording_request(
                    "out.webm", 10.0, 20.0, **kwargs)
        with self.assertRaises(ValueError):
            game_recording.build_recording_request(
                "", 10.0, 20.0)
        with self.assertRaises(ValueError):
            game_recording.build_recording_request(
                "out.webm", 20.0, 10.0)

    def test_start_stop_restores_previous(self):
        api = FakeRecordingApi()
        session = game_recording.GameRecordingSession(
            api, env={"MONTAGE_GAME_RECORDING": "1"})
        self.assertTrue(session.start("out.webm", 10.0, 20.0))
        self.assertTrue(api.posts[0]["enforceFrameRate"])
        self.assertTrue(session.stop())
        self.assertFalse(api.posts[-1]["recording"])
        self.assertEqual(session.diagnostics["status"], "stopped")

    def test_start_failure_disables_without_raising(self):
        api = FakeRecordingApi(fail_post=True)
        session = game_recording.GameRecordingSession(
            api, env={"MONTAGE_GAME_RECORDING": "1"})
        self.assertFalse(session.start("out.webm", 10.0, 20.0))
        self.assertEqual(session.diagnostics["status"], "disabled")
        self.assertTrue(session.stop())


if __name__ == "__main__":
    unittest.main()
