"""Park the mouse cursor out of the filmed frame (fix53b).

2113 harsh review / Gemini: cursor and HUD left in frame.  The HUD
is hidden through the Replay API render flags (hud.py); the cursor
is not a render flag.  Conventional screen capture (the fallback
when game-side recording fails) captures the OS cursor, and LoL's
own software cursor follows the mouse position, so during filming
the cursor is parked in the bottom-right screen corner -- the
sprite is anchored at its top-left hotspot, so at (w-1, h-1) it
sits essentially off-screen -- and ShowCursor is asked to hide it.

Guarantees, mirroring hud.py: parking never stops filming (any
failure is a no-op), the original position is restored afterwards
only if the cursor is still where we parked it (never yank the
mouse away from a user who moved it), and the ShowCursor display
counter is balanced.  Opt out with MONTAGE_PARK_CURSOR=0.

Note: dor.gg recording footage already has cursor/HUD baked in;
nothing here can remove those.  This only covers footage this app
films itself.
"""
from __future__ import annotations

import os
import sys


def _win32_ops():
    """(get_pos, set_pos, screen_size, show_cursor) via user32."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    def get_pos():
        point = wintypes.POINT()
        if not user32.GetCursorPos(ctypes.byref(point)):
            raise OSError("GetCursorPos failed")
        return (point.x, point.y)

    def set_pos(x, y):
        if not user32.SetCursorPos(int(x), int(y)):
            raise OSError("SetCursorPos failed")

    def screen_size():
        # SM_CXSCREEN / SM_CYSCREEN (primary monitor; LoL filming
        # is on the primary display in this app's flow).
        return (user32.GetSystemMetrics(0),
                user32.GetSystemMetrics(1))

    def show_cursor(visible):
        return user32.ShowCursor(bool(visible))

    return get_pos, set_pos, screen_size, show_cursor


class CursorPark:
    """Context manager: park + hide the cursor, restore after.

    ``ops`` is injectable for tests: (get_pos, set_pos,
    screen_size, show_cursor).  ``parked`` records whether parking
    actually happened, for the filming log.
    """

    def __init__(self, ops=None, enabled=None):
        if enabled is None:
            enabled = os.environ.get(
                "MONTAGE_PARK_CURSOR", "1") not in (
                    "0", "false", "off", "no")
        self.enabled = bool(enabled)
        self._ops = ops
        self.parked = False
        self._original = None
        self._parked_at = None
        self._hide_calls = 0

    def __enter__(self):
        if not self.enabled:
            return self
        try:
            if self._ops is None:
                if sys.platform != "win32":
                    return self
                self._ops = _win32_ops()
            get_pos, set_pos, screen_size, show_cursor = self._ops
            width, height = screen_size()
            if width <= 1 or height <= 1:
                return self
            self._original = get_pos()
            self._parked_at = (width - 1, height - 1)
            set_pos(*self._parked_at)
            self.parked = True
            # Hide as well; balance the counter in __exit__.
            for _ in range(10):
                self._hide_calls += 1
                if show_cursor(False) < 0:
                    break
        except Exception:
            # Never stop filming over the cursor.
            self.parked = False
            self._hide_calls = 0
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._ops is not None:
            get_pos, set_pos, _size, show_cursor = self._ops
            try:
                for _ in range(self._hide_calls):
                    show_cursor(True)
            except Exception:
                pass
            self._hide_calls = 0
            try:
                if (self.parked and self._original is not None
                        and get_pos() == self._parked_at):
                    set_pos(*self._original)
            except Exception:
                pass
        self.parked = False
        return False
