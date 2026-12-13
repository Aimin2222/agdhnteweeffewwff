"""Regression: real replay client returns None for absent render flags.

Observed 2026-12-12 on the real machine: filming preparation stopped
with "render: interfaceQuests が真偽値ではありません: None".  None in a
render/playback *response* means "no value" and must be treated as an
absent key; sending None (set_render) stays strict, and genuinely
wrong types still raise.  Synthetic data only.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.replay_api import ReplayAPI, ReplayApiError
from montage_studio.hud import ALL_FLAGS, HudSession, clear_pending_restore


class FakeAPI(ReplayAPI):
    def __init__(self, payloads):
        super().__init__()
        self.payloads = payloads
        self.posts = []

    def get(self, path):
        return self.payloads[path]

    def post(self, path, body):
        self.posts.append((path, dict(body)))
        # Stateful like the real client: render() read-back
        # (fix48 HUD verification) reflects the write.
        render = self.payloads.get("/replay/render")
        if isinstance(render, dict):
            render.update(body)
        return {}


REAL_RENDER = {
    "cameraMode": "top",
    "cameraAttached": True,
    "selectionName": "Alpha",
    "fieldOfView": 50.0,
    "cameraPosition": {"x": 1.0, "y": 2.0, "z": 3.0},
    "selectionOffset": {"x": 0.0, "y": 0.0, "z": 0.0},
    "cameraRotation": {"x": 0.0, "y": 56.0, "z": 0.0},
    "interfaceAll": True,
    "interfaceQuests": None,          # the real-machine value
    "interfaceAnnounce": None,
    "healthBarChampions": True,
    "floatingText": None,
}


class RenderNoneTests(unittest.TestCase):
    def test_interface_quests_none_is_absent_not_error(self):
        api = FakeAPI({"/replay/render": dict(REAL_RENDER)})
        r = api.render()
        self.assertNotIn("interfaceQuests", r)
        self.assertNotIn("interfaceAnnounce", r)
        self.assertNotIn("floatingText", r)
        self.assertEqual(r["interfaceAll"], True)
        self.assertEqual(r["cameraMode"], "top")

    def test_other_render_fields_none(self):
        payload = dict(REAL_RENDER, fieldOfView=None, cameraAttached=None,
                       cameraMode=None, selectionName=None,
                       cameraPosition=None, selectionOffset=None,
                       cameraRotation=None)
        api = FakeAPI({"/replay/render": payload})
        r = api.render()
        for key in ("fieldOfView", "cameraAttached", "cameraMode",
                    "selectionName", "cameraPosition",
                    "selectionOffset", "cameraRotation"):
            self.assertNotIn(key, r)

    def test_wrong_types_still_raise(self):
        for payload in ({"interfaceQuests": "off"},
                        {"fieldOfView": "wide"},
                        {"cameraAttached": 1}):
            api = FakeAPI({"/replay/render": payload})
            with self.assertRaises(ReplayApiError, msg=repr(payload)):
                api.render()

    def test_playback_none_fields(self):
        api = FakeAPI({"/replay/playback": {
            "time": 10.0, "length": 100.0, "speed": None,
            "paused": None, "seeking": False}})
        pb = api.playback()
        self.assertEqual(pb["time"], 10.0)
        self.assertNotIn("speed", pb)
        self.assertNotIn("paused", pb)

    def test_sending_none_stays_strict(self):
        api = FakeAPI({})
        with self.assertRaises(ReplayApiError):
            api.set_render(interfaceQuests=None)
        with self.assertRaises(ReplayApiError):
            api.set_render(fieldOfView=None)
        self.assertEqual(api.posts, [])


class HudWithNoneFlagsTests(unittest.TestCase):
    def setUp(self):
        clear_pending_restore()

    def tearDown(self):
        clear_pending_restore()

    def test_hide_restore_with_none_flags(self):
        api = FakeAPI({"/replay/render": dict(REAL_RENDER)})
        session = HudSession(api)
        session.hide()
        self.assertTrue(session.hide_confirmed)
        # Saved set covers every flag; unknown ones restore visible.
        self.assertEqual(set(session.saved), set(ALL_FLAGS))
        self.assertTrue(session.saved["interfaceQuests"])
        self.assertTrue(session.restore())
        hide_body = api.posts[0][1]
        restore_body = api.posts[1][1]
        self.assertFalse(hide_body["interfaceQuests"])
        self.assertTrue(restore_body["interfaceQuests"])
        self.assertTrue(restore_body["healthBarChampions"])


if __name__ == "__main__":
    unittest.main()
