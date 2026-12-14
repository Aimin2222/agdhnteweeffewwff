"""キーフレーム撮影（sequence_capture）の合成データテスト。実機不要。"""
import math
import threading
import unittest
from types import SimpleNamespace

from core.camera import CameraPlan
from core.effects import Template
from montage_studio.sequence_capture import (
    SEQUENCE_UNVERIFIED_NOTE_JA,
    SequenceApiProxy,
    build_sequence_keyframes,
    clear_sequence,
    make_camera_plan,
    post_sequence,
    sample_target_trajectory,
    sequence_enabled,
)


class FakePlan:
    """offset/rotation/fov が固定値の CameraPlan 互換スタブ。"""

    def __init__(self, rotation=None):
        self._rotation = {"x": 1.0, "y": 2.0, "z": 0.0} \
            if rotation is None else rotation

    def offset_at(self, t):
        # fix63: distance 1250 at FOV55 is inside the normal
        # occupancy band (8-14%), so the solver keeps the
        # desired offset exactly (a closer offset would be
        # pushed out to the band top by design).
        return (0.0, 1000.0, -750.0)

    def rotation_at(self, t):
        return self._rotation(t) if callable(self._rotation) else self._rotation

    def fov_at(self, t):
        return 55.0


class BuildKeyframesTests(unittest.TestCase):
    SAMPLES = [(100.0, (0.0, 0.0, 0.0)), (102.0, (200.0, 0.0, -100.0))]

    def test_absolute_position_is_target_plus_offset(self):
        seq = build_sequence_keyframes(
            self.SAMPLES, FakePlan(), 100.0, 102.0, step=0.5)
        positions = seq["cameraPosition"]
        self.assertEqual([p["time"] for p in positions],
                         [100.0, 100.5, 101.0, 101.5, 102.0])
        # t=101: 対象は線形補間で (100, 0, -50)、+offset
        for axis, want in (("x", 100.0), ("y", 1000.0),
                           ("z", -800.0)):
            self.assertAlmostEqual(positions[2]["value"][axis],
                                   want, places=4)
        [self.assertAlmostEqual(positions[0]["value"][a], w, places=4) for a, w in (("x", 0.0), ("y", 1000.0), ("z", -750.0))]
        [self.assertAlmostEqual(positions[-1]["value"][a], w, places=4) for a, w in (("x", 200.0), ("y", 1000.0), ("z", -850.0))]
        # fix63: quasi-dense linear keys on every channel
        # (smoothStep eased velocity to zero at each key).
        for channel in ("cameraPosition", "cameraRotation",
                        "fieldOfView"):
            blends = [k["blend"] for k in seq[channel]]
            self.assertTrue(all(b == "linear" for b in blends),
                            channel)
        self.assertEqual([k["value"] for k in seq["fieldOfView"]],
                         [55.0] * 5)
        # fix60: analytic look-at rotation, not plan rotation.
        rot0 = seq["cameraRotation"][0]["value"]
        self.assertAlmostEqual(rot0["x"], 0.0, places=4)
        self.assertGreater(rot0["y"], 40.0)

    def test_playback_speed_fixed_one_at_start_and_end(self):
        seq = build_sequence_keyframes(
            self.SAMPLES, FakePlan(), 100.0, 102.0, step=0.5)
        self.assertEqual(seq["playbackSpeed"], [
            {"time": 100.0, "value": 1.0, "blend": "linear"},
            {"time": 102.0, "value": 1.0, "blend": "linear"},
        ])

    def test_end_included_when_step_does_not_divide(self):
        seq = build_sequence_keyframes(
            self.SAMPLES, FakePlan(), 100.0, 101.0, step=0.3)
        times = [p["time"] for p in seq["cameraPosition"]]
        self.assertEqual(times[0], 100.0)  # fix63 quasi-dense
        self.assertEqual(times[-1], 101.0)
        self.assertLessEqual(len(times), 5)

    def test_target_clamped_outside_sample_range(self):
        seq = build_sequence_keyframes(
            self.SAMPLES, FakePlan(), 99.0, 103.0, step=1.0)
        positions = seq["cameraPosition"]
        [self.assertAlmostEqual(positions[0]["value"][a], w, places=4) for a, w in (("x", 0.0), ("y", 1000.0), ("z", -750.0))]
        [self.assertAlmostEqual(positions[-1]["value"][a], w, places=4) for a, w in (("x", 200.0), ("y", 1000.0), ("z", -850.0))]

    def test_rotation_none_times_omitted(self):
        plan = FakePlan(rotation=lambda t: None if t < 101.0
                        else {"x": 3.0, "y": 4.0, "z": 0.0})
        seq = build_sequence_keyframes(self.SAMPLES, plan, 100.0, 102.0,
                                       step=0.5)
        # fix60/62: rotation is analytic look-at, plan
        # rotation (incl. None) is not used.
        self.assertEqual([k["time"] for k in seq["cameraRotation"]],
                         [k["time"] for k in seq["cameraPosition"]])
        plan_none = FakePlan(rotation=lambda t: None)
        seq_none = build_sequence_keyframes(
            self.SAMPLES, plan_none, 100.0, 102.0, step=0.5)
        self.assertTrue(seq_none["cameraRotation"])

    def test_validation_errors(self):
        plan = FakePlan()
        with self.assertRaises(ValueError):  # サンプル 1 点
            build_sequence_keyframes([(100.0, (0, 0, 0))], plan, 100, 102)
        with self.assertRaises(ValueError):  # 時刻が逆行
            build_sequence_keyframes(
                [(102.0, (0, 0, 0)), (100.0, (0, 0, 0))], plan, 100, 102)
        with self.assertRaises(ValueError):  # 時刻が同値（単調増加でない）
            build_sequence_keyframes(
                [(100.0, (0, 0, 0)), (100.0, (1, 0, 0))], plan, 100, 102)
        with self.assertRaises(ValueError):  # 非有限座標
            build_sequence_keyframes(
                [(100.0, (0, 0, 0)), (102.0, (math.nan, 0, 0))],
                plan, 100, 102)
        with self.assertRaises(ValueError):  # 非有限時刻
            build_sequence_keyframes(
                [(100.0, (0, 0, 0)), (math.inf, (0, 0, 0))], plan, 100, 102)
        with self.assertRaises(ValueError):  # 区間が逆
            build_sequence_keyframes(self.SAMPLES, plan, 102, 100)
        with self.assertRaises(ValueError):  # step 不正
            build_sequence_keyframes(self.SAMPLES, plan, 100, 102, step=0)


class FakeSamplingApi:
    """playback のたびに台本の時刻へ進むフェイク。

    対象位置は (t*100, 0, 0)、selectionOffset は (0, 500, -800) 固定で、
    cameraPosition = 対象 + offset を返す。
    """

    def __init__(self, times, render_override=None, on_playback=None):
        self._times = list(times)
        self._index = 0
        self.current = self._times[0]
        self.render_override = render_override
        self.on_playback = on_playback
        self.seek_calls = []
        self.playback_calls = []

    def seek(self, t):
        self.seek_calls.append(t)
        return t

    def set_playback(self, **kw):
        self.playback_calls.append(kw)

    def playback(self):
        self.current = self._times[min(self._index, len(self._times) - 1)]
        self._index += 1
        if self.on_playback is not None:
            self.on_playback(self._index)
        return {"time": self.current, "paused": False, "speed": 1.0}

    def render(self):
        if self.render_override is not None:
            return self.render_override
        return {
            "cameraPosition": {"x": self.current * 100.0,
                               "y": 500.0, "z": -800.0},
            "selectionOffset": {"x": 0.0, "y": 500.0, "z": -800.0},
        }


class SampleTrajectoryTests(unittest.TestCase):
    def test_estimates_target_and_pauses_at_end(self):
        api = FakeSamplingApi([100.0, 100.5, 101.0, 101.5, 102.0])
        progress = []
        samples = sample_target_trajectory(
            api, 100.0, 102.0, progress=progress.append, poll_interval=0)
        self.assertEqual(api.seek_calls, [100.0])
        self.assertEqual(api.playback_calls[0],
                         {"paused": False, "speed": 1.0})
        self.assertEqual(api.playback_calls[-1],
                         {"paused": True, "speed": 1.0})
        self.assertEqual([t for t, _ in samples],
                         [100.0, 100.5, 101.0, 101.5, 102.0])
        # 対象 = cameraPosition - selectionOffset = (t*100, 0, 0)
        self.assertEqual(samples[2][1], (10100.0, 0.0, 0.0))
        self.assertTrue(progress)

    def test_non_advancing_samples_discarded(self):
        api = FakeSamplingApi([100.0, 100.0, 100.0, 101.0, 102.0])
        samples = sample_target_trajectory(api, 100.0, 102.0,
                                           poll_interval=0)
        self.assertEqual([t for t, _ in samples], [100.0, 101.0, 102.0])

    def test_cancel_pauses_and_raises(self):
        stop = threading.Event()
        api = FakeSamplingApi(
            [100.0, 100.5, 101.0, 101.5, 102.0],
            on_playback=lambda n: stop.set() if n >= 2 else None)
        with self.assertRaises(RuntimeError) as ctx:
            sample_target_trajectory(api, 100.0, 102.0, stop=stop,
                                     poll_interval=0)
        self.assertEqual(str(ctx.exception), "CANCELLED_NO_RETRY")
        self.assertEqual(api.playback_calls[-1],
                         {"paused": True, "speed": 1.0})

    def test_missing_render_field_raises_and_pauses(self):
        api = FakeSamplingApi(
            [100.0, 101.0, 102.0],
            render_override={"cameraPosition": {"x": 0, "y": 0, "z": 0}})
        with self.assertRaises(RuntimeError):
            sample_target_trajectory(api, 100.0, 102.0, poll_interval=0)
        self.assertEqual(api.playback_calls[-1],
                         {"paused": True, "speed": 1.0})

    def test_timeout_raises_and_pauses(self):
        api = FakeSamplingApi([100.0])  # 時刻が進まない
        with self.assertRaises(RuntimeError):
            sample_target_trajectory(api, 100.0, 100.2, poll_interval=0.01,
                                     timeout_margin=0.05)
        self.assertEqual(api.playback_calls[-1],
                         {"paused": True, "speed": 1.0})


class FakeApi:
    def __init__(self):
        self.render_calls = []
        self.playback_calls = []
        self.post_calls = []
        self.custom_value = "delegated"

    def render(self):
        return {"selectionName": "Hero", "cameraMode": "top",
                "cameraAttached": True}

    def set_render(self, **kw):
        self.render_calls.append(kw)

    def set_playback(self, **kw):
        self.playback_calls.append(kw)

    def post(self, path, body):
        self.post_calls.append((path, body))
        return {"ok": True}

    def playerlist(self):
        return [{"championName": "Synthetic"}]


class ProxyTests(unittest.TestCase):
    def test_pose_writes_dropped_after_one_post(self):
        # fix63: baseline pose writes pass before playing;
        # the first playing pose write clears the selection
        # and POSTs the sequence exactly once; pose writes
        # are then dropped for the whole shot, including
        # while paused (pause never clears/re-posts).
        api = FakeApi()
        sequence = {"cameraPosition": []}
        proxy = SequenceApiProxy(api, sequence)
        pose = {"selectionOffset": {"x": 0, "y": 1, "z": 2},
                "cameraRotation": {"x": 0, "y": 1, "z": 0},
                "fieldOfView": 55.0}
        proxy.set_render(**pose)  # 再生前（基準取得）は通る
        self.assertEqual(api.render_calls, [pose])
        self.assertEqual(proxy.suppressed_writes, 0)
        self.assertEqual(api.post_calls, [])

        proxy.set_playback(paused=False)
        self.assertTrue(proxy.playing)
        proxy.set_render(**pose)  # 選択解除＋sequence 1回POST
        self.assertEqual(proxy.sequence_posts, 1)
        self.assertEqual(api.post_calls,
                         [("/replay/sequence", sequence)])
        self.assertEqual(api.render_calls[-1], {
            "selectionName": "", "cameraAttached": False,
            "cameraMode": "fps"})
        self.assertEqual(proxy.suppressed_writes, 1)

        proxy.set_render(interfaceAll=False, **pose)  # HUD は通す
        self.assertEqual(api.render_calls[-1], {"interfaceAll": False})
        self.assertEqual(proxy.suppressed_writes, 2)

        proxy.set_render(healthBarChampions=True)  # 姿勢キー無しは通常委譲
        self.assertEqual(api.render_calls[-1],
                         {"healthBarChampions": True})
        self.assertEqual(proxy.suppressed_writes, 2)

        proxy.set_playback(paused=True)
        self.assertFalse(proxy.playing)
        proxy.set_render(**pose)  # 一時停止中も解除せず落とす
        self.assertNotEqual(api.render_calls[-1], pose)
        self.assertEqual(proxy.suppressed_writes, 3)
        self.assertEqual(proxy.sequence_posts, 1)
        self.assertTrue(proxy.sequence_active)

        proxy.set_playback(paused=False)  # 再開でも再POSTしない
        proxy.set_render(**pose)
        self.assertEqual(proxy.sequence_posts, 1)
        self.assertEqual(len(api.post_calls), 1)
        self.assertEqual(api.playback_calls,
                         [{"paused": False}, {"paused": True},
                          {"paused": False}])

    def test_delegation_and_sequence_post(self):
        api = FakeApi()
        proxy = SequenceApiProxy(api)
        self.assertEqual(proxy.playerlist(),
                         [{"championName": "Synthetic"}])
        self.assertEqual(proxy.custom_value, "delegated")
        proxy.set_playback(paused=False)
        # 再生中でも sequence の解除 POST は委譲される
        self.assertEqual(clear_sequence(proxy), {"ok": True})
        self.assertEqual(api.post_calls, [("/replay/sequence", {})])
        self.assertIs(proxy.api, api)


class EnvTests(unittest.TestCase):
    def test_default_on_and_disable_values(self):
        self.assertTrue(sequence_enabled({}))
        self.assertTrue(sequence_enabled({"MONTAGE_SEQUENCE_CAMERA": "1"}))
        self.assertTrue(sequence_enabled({"MONTAGE_SEQUENCE_CAMERA": ""}))
        for value in ("0", "false", "off", " FALSE ", "Off"):
            self.assertFalse(
                sequence_enabled({"MONTAGE_SEQUENCE_CAMERA": value}), value)


class MakePlanTests(unittest.TestCase):
    def test_plan_from_real_template(self):
        template = Template(
            style="third_cinema", intensity="strong", motion_arc=8.0,
            motion_dolly=2.0, motion_profile="cinematic",
            third_dist=1100.0, third_elev=32.0, dist_scale=0.9,
            scene_keyframes=[{"time": -1.0, "yaw": 5.0, "zoom": 0.0,
                              "fov": 0.0}],
            smart_composition=True)
        player = SimpleNamespace(team="CHAOS")
        kills = [SimpleNamespace(time=101.0), SimpleNamespace(time=103.5)]
        plan = make_camera_plan(template, player, kills, 98.0, 106.0,
                                initial_offset=(300.0, 999.0, 400.0))
        self.assertIsInstance(plan, CameraPlan)
        self.assertEqual(plan.style, "third_cinema")
        self.assertEqual(plan.intensity, 1.4)  # strong -> amp()
        self.assertEqual(plan.kill_time, 101.0)
        self.assertEqual(plan.kill_times, (101.0, 103.5))
        self.assertEqual(plan.team, "CHAOS")
        self.assertEqual(plan.camera_control_mode, "fixed_auto")
        self.assertEqual(plan.rig.mode, "fps")
        self.assertTrue(plan.rig.third)
        self.assertAlmostEqual(plan.rig.h[0], 0.6)
        self.assertAlmostEqual(plan.rig.h[1], 0.8)
        self.assertIsInstance(plan.scene_keyframes, tuple)
        self.assertTrue(plan.smart_composition)
        self.assertEqual(plan.motion_arc, 8.0)
        self.assertEqual(plan.third_dist, 1100.0)
        # fixed_auto では速度 1.0 固定、姿勢・回転が有限値で取れる
        self.assertEqual(plan.speed_at(101.0), 1.0)
        offset = plan.offset_at(101.0)
        self.assertTrue(all(math.isfinite(v) for v in offset))
        self.assertIsNotNone(plan.rotation_at(101.0))

    def test_plan_defaults_without_offset_or_kills(self):
        template = SimpleNamespace(
            style="cinema", intensity="natural", motion_arc=0.0,
            motion_dolly=0.0, motion_profile="smooth", third_dist=950.0,
            third_elev=28.0, dist_scale=0.8, scene_keyframes=None,
            smart_composition=False)
        plan = make_camera_plan(template, SimpleNamespace(team="ORDER"),
                                [], 100.0, 104.0)
        self.assertEqual(plan.rig.h, (0.0, -1.0))
        self.assertEqual(plan.intensity, 0.6)  # natural
        self.assertEqual(plan.kill_time, 102.0)  # 区間中央
        self.assertEqual(plan.kill_times, ())
        self.assertEqual(plan.scene_keyframes, ())


class PostSequenceTests(unittest.TestCase):
    def test_post_and_clear(self):
        api = FakeApi()
        sequence = {"cameraPosition": []}
        self.assertEqual(post_sequence(api, sequence), {"ok": True})
        self.assertEqual(clear_sequence(api), {"ok": True})
        self.assertEqual(api.post_calls, [
            ("/replay/sequence", sequence),
            ("/replay/sequence", {}),
        ])

    def test_exception_propagates(self):
        class BrokenApi:
            def post(self, path, body):
                raise ConnectionError("synthetic failure")

        with self.assertRaises(ConnectionError):
            post_sequence(BrokenApi(), {})
        with self.assertRaises(ConnectionError):
            clear_sequence(BrokenApi())

    def test_unverified_note_is_japanese(self):
        self.assertIn("実機未検証", SEQUENCE_UNVERIFIED_NOTE_JA)


if __name__ == "__main__":
    unittest.main()
