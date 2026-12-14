# -*- coding: utf-8 -*-
"""LoL-window-only capture (Aimin 2026-12-14: 全画面録画している).

The fallback screen capture used plain gdigrab "desktop"
first, recording the whole screen.  It must capture only
the LoL client area (region capture), with title capture
second, and never widen to the full desktop.
"""
import ctypes
import unittest
from unittest import mock

from roast_app import material
from roast_app.material import (
    RoastMaterialError, _capture_argv, game_window_client_rect)


class FakeUser32:
    def __init__(self, hwnd=1234, client=(0, 0, 1921, 1081),
                 origin=(100, 50)):
        self.hwnd = hwnd
        self.client = client
        self.origin = origin
        self.foregrounded = False

    def FindWindowW(self, _cls, title):
        assert title == material.GAME_WINDOW_TITLE
        return self.hwnd

    def ShowWindow(self, hwnd, cmd):
        return True

    def SetForegroundWindow(self, hwnd):
        self.foregrounded = True
        return True

    def GetClientRect(self, hwnd, rect_ref):
        rect = ctypes.cast(
            rect_ref, ctypes.POINTER(type(rect_ref._obj))).contents
        rect.left, rect.top, rect.right, rect.bottom = self.client
        return True

    def ClientToScreen(self, hwnd, point_ref):
        point = ctypes.cast(
            point_ref, ctypes.POINTER(type(point_ref._obj))).contents
        point.x, point.y = self.origin
        return True


class WindowRectTest(unittest.TestCase):
    def test_client_rect_even_dimensions_and_foreground(self):
        user32 = FakeUser32()
        with mock.patch.object(material.time, "sleep",
                               lambda _s: None):
            rect = game_window_client_rect(user32=user32)
        self.assertEqual(rect, (100, 50, 1920, 1080))
        self.assertTrue(user32.foregrounded)

    def test_missing_window_raises(self):
        with self.assertRaises(RoastMaterialError):
            game_window_client_rect(user32=FakeUser32(hwnd=0))

    def test_tiny_window_raises(self):
        user32 = FakeUser32(client=(0, 0, 200, 100))
        with mock.patch.object(material.time, "sleep",
                               lambda _s: None):
            with self.assertRaises(RoastMaterialError):
                game_window_client_rect(user32=user32)


class CaptureArgvRegionTest(unittest.TestCase):
    def test_region_args_before_input(self):
        argv = _capture_argv("ffmpeg", "desktop", "raw.mkv",
                             region=(100, 50, 1920, 1080))
        self.assertEqual(argv[argv.index("-offset_x") + 1], "100")
        self.assertEqual(argv[argv.index("-offset_y") + 1], "50")
        self.assertEqual(argv[argv.index("-video_size") + 1],
                         "1920x1080")
        self.assertLess(argv.index("-video_size"), argv.index("-i"))

    def test_no_region_no_offset(self):
        argv = _capture_argv(
            "ffmpeg", "title=League of Legends (TM) Client",
            "raw.mkv")
        self.assertNotIn("-offset_x", argv)
        self.assertNotIn("-video_size", argv)


class CaptureSourcesTest(unittest.TestCase):
    def test_capture_never_uses_plain_desktop(self):
        # The realtime capture must build region/title sources
        # only; a bare "desktop" source records everything.
        import inspect
        source = inspect.getsource(material.capture_segment_realtime)
        self.assertIn("game_window_client_rect", source)
        self.assertNotIn('sources = ["desktop"', source)


if __name__ == "__main__":
    unittest.main()
