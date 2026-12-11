"""Pre-capture camera auto-preparation and replay camera wording.

The user selects the target player in the app, so filming must not
stop with "set the camera to top view locked on the target first":
the app pauses at 1x and switches to the manual camera (top view)
following the selected target by itself, reads the state back, and
only stops when the state still does not match.  Camera wording in
logs/UI follows the LoL replay screen （手動カメラ / 自動カメラ・
三人称（対象を追従） / 一人称（FPS）).
"""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.camera import STYLES
from core.players import Player
from montage_studio.live_capture import (
    FILMING_CAMERA_LABEL, MANUAL_CAMERA_LABEL, _capture_ready,
    _prepare_capture_state, _target_selection_name)
from montage_studio.planner import PlanError

TARGET = Player(0, "Owner", "Owner#X", "", "Ahri", "ORDER",
                selection_name="Ahri")


class FakeAPI:
    def __init__(self, pb=None, state=None, apply_writes=True):
        self.pb = {"time": 1.0, "length": 9.0, "paused": True,
                   "speed": 1.0, "seeking": False}
        self.pb.update(pb or {})
        self.state = {"selectionName": "Ahri", "cameraMode": "top",
                      "cameraAttached": True,
                      "selectionOffset": {"x": 0., "y": 0., "z": 0.},
                      "cameraRotation": {"x": 0., "y": 50., "z": 0.},
                      "fieldOfView": 65.}
        self.state.update(state or {})
        self.apply_writes = apply_writes
        self.writes = []

    def playback(self):
        return copy.deepcopy(self.pb)

    def render(self):
        return copy.deepcopy(self.state)

    def set_playback(self, **kw):
        self.writes.append(("set_playback", kw))
        if self.apply_writes:
            self.pb.update(kw)

    def set_render(self, **kw):
        self.writes.append(("set_render", kw))
        if self.apply_writes:
            self.state.update(kw)


class PrepareCaptureStateTest(unittest.TestCase):
    def test_already_prepared_writes_nothing(self):
        api = FakeAPI()
        log = []
        state = _prepare_capture_state(api, TARGET, log.append, interval=0)
        self.assertEqual(api.writes, [])
        self.assertEqual(state[1], 9.0)
        self.assertIn("設定済み", log[0])
        self.assertIn(MANUAL_CAMERA_LABEL, log[0])

    def test_auto_sets_pause_speed_and_target_camera(self):
        api = FakeAPI(pb={"paused": False, "speed": 8.0},
                      state={"selectionName": "C3", "cameraMode": "fps",
                             "cameraAttached": False})
        log = []
        _prepare_capture_state(api, TARGET, log.append, interval=0)
        self.assertIn(("set_playback", {"paused": True, "speed": 1.}),
                      api.writes)
        self.assertIn(("set_render", {"selectionName": "Ahri",
                                       "cameraMode": "top",
                                       "cameraAttached": True}),
                      api.writes)
        self.assertTrue(api.pb["paused"])
        self.assertEqual(api.pb["speed"], 1.)
        self.assertEqual(api.state["selectionName"], "Ahri")
        self.assertIn("自動設定しました", log[0])
        self.assertIn(MANUAL_CAMERA_LABEL, log[0])
        self.assertIn("追従", log[0])

    def test_only_writes_what_is_missing(self):
        # Playback already paused at 1x; only the camera is wrong.
        api = FakeAPI(state={"cameraMode": "fps"})
        _prepare_capture_state(api, TARGET, interval=0)
        self.assertEqual([kind for kind, _ in api.writes], ["set_render"])

    def test_selection_alias_counts_as_target(self):
        # The API may report the summoner name for the same target;
        # that is already following the target, so no write is sent.
        api = FakeAPI(state={"selectionName": "Owner"})
        _prepare_capture_state(api, TARGET, interval=0)
        self.assertEqual(api.writes, [])

    def test_unfixable_state_stops_with_reason(self):
        api = FakeAPI(pb={"paused": False, "speed": 8.0},
                      state={"selectionName": "C3", "cameraMode": "fps",
                             "cameraAttached": False},
                      apply_writes=False)
        with self.assertRaises(PlanError) as ctx:
            _prepare_capture_state(api, TARGET, interval=0)
        self.assertIn("一時停止・1倍速にできませんでした", str(ctx.exception))

    def test_wrong_target_after_prepare_stops(self):
        api = FakeAPI(state={"selectionName": "C3"})
        with self.assertRaises(PlanError):
            _capture_ready(api, TARGET)

    def test_expected_length_mismatch_stops_before_writes(self):
        api = FakeAPI(pb={"paused": False, "speed": 8.0})
        with self.assertRaises(PlanError):
            _prepare_capture_state(api, TARGET, expected_length=99.0,
                                   interval=0)
        self.assertEqual(api.writes, [])

    def test_selection_name_falls_back_to_champion(self):
        player = Player(1, "Other", "Other#X", "", "Lux", "CHAOS")
        self.assertEqual(_target_selection_name(player), "Lux")
        self.assertEqual(_target_selection_name(TARGET), "Ahri")


class CameraWordingTest(unittest.TestCase):
    def test_labels_use_replay_screen_wording(self):
        self.assertIn("手動カメラ", MANUAL_CAMERA_LABEL)
        self.assertIn("自動カメラ", FILMING_CAMERA_LABEL)
        self.assertIn("三人称", FILMING_CAMERA_LABEL)
        self.assertIn("対象を追従", FILMING_CAMERA_LABEL)

    def test_style_display_names(self):
        for label in STYLES.values():
            self.assertNotIn("俯瞰", label)
        self.assertIn("手動カメラ", STYLES["top"])
        self.assertIn("自動カメラ", STYLES["third"])
        self.assertIn("対象を追従", STYLES["third"])
        self.assertIn("一人称（FPS）", STYLES["fps"])


if __name__ == "__main__":
    unittest.main()
