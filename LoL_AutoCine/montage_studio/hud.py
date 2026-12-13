"""HUD control for filming: hide the interface, keep champion HP bars.

Ported from the Trial's core/hud.py (reference only; the Trial itself
is unchanged).  Flag names are Replay API render properties, the same
ones the Lolnam Editor UI operates.  There is no per-champion / ally / enemy health-bar flag in the
Replay API render properties (verified against the LeagueDirector
field names and the Lolnam Editor render schema, fix42): only the
category flags healthBarChampions/Structures/Wards/Pets/Minions
exist.  So 'target and victim only' is impossible; the choice is
all champions' bars or none (keep_champion_bars).  Every interface
element (score, minimap, chat, frames, ...) hides either way.

Restoration guarantee (fix26): "we hid the HUD" and "we restored it"
are tracked separately.  Hiding records the previous value of EVERY
flag we touch -- a partial render() dict (missing keys, wrong types,
or a failed read) defaults the unknown flags to visible (True), so
restoration always writes the full flag set back instead of leaving
the flags we could not read stuck hidden.  A hide whose write raised
may still have been applied server-side, so it still counts as
"attempted" and restoration is still tried.  A failed restoration is
kept as a pending restore (module level, plus the return value) so
the next hide/restore call carries it over instead of forgetting it.

Preferred API is the ``hidden_hud`` context manager / ``HudSession``:
restoration is attempted in a finally-equivalent path even when the
filming body raises, and a restoration failure never masks the
original exception.  ``hide_hud``/``restore_hud`` keep their legacy
signatures for existing callers.  A failure to change the HUD never
stops filming.
"""
from __future__ import annotations

import threading
from contextlib import contextmanager

INTERFACE_FLAGS = [
    "interfaceAll", "interfaceReplay", "interfaceScore",
    "interfaceScoreboard", "interfaceFrames", "interfaceMinimap",
    "interfaceTimeline", "interfaceChat", "interfaceTarget",
    "interfaceQuests", "interfaceAnnounce", "interfaceKillCallouts",
    "interfaceNeutralTimers",
]
BAR_FLAGS = [
    "healthBarChampions", "healthBarStructures", "healthBarWards",
    "healthBarPets", "healthBarMinions",
]
OTHER_FLAGS = ["floatingText", "outlineSelect", "outlineHover"]
ALL_FLAGS = INTERFACE_FLAGS + BAR_FLAGS + OTHER_FLAGS

# Restoration that failed and must be carried into the next call.
# One replay client exists at a time, so one pending slot is enough;
# the oldest (original pre-hide) values win when merging.
_pending_lock = threading.Lock()
_pending_restore: dict = {}


def hide_values(keep_champion_bars: bool = False) -> dict:
    """Render values that hide the HUD but keep champion HP bars."""
    vals = {k: False for k in ALL_FLAGS}
    if keep_champion_bars:
        vals["healthBarChampions"] = True
    return vals


def _full_saved(before) -> dict:
    """Previous values for every flag; unknown/non-bool -> visible.

    This is what makes restoration complete even when render()
    returned a partial dict: flags we could not read are restored to
    visible rather than left at whatever hide set them to.
    """
    if not isinstance(before, dict):
        before = {}
    return {k: before[k] if isinstance(before.get(k), bool) else True
            for k in ALL_FLAGS}


def _remember_pending(saved: dict) -> None:
    with _pending_lock:
        for key, value in saved.items():
            _pending_restore.setdefault(key, value)


def _take_pending() -> dict:
    with _pending_lock:
        pending = dict(_pending_restore)
        _pending_restore.clear()
        return pending


def pending_restore() -> dict:
    """Copy of the carried-over restoration still owed, or {}."""
    with _pending_lock:
        return dict(_pending_restore)


def clear_pending_restore() -> None:
    """Explicitly abandon a carried-over restoration (tests / reset)."""
    with _pending_lock:
        _pending_restore.clear()


def _attempt_restore(api, saved: dict) -> bool:
    """Write the full saved flag set back; True on success."""
    try:
        api.set_render(**_full_saved(saved))
    except Exception:
        return False
    return True


def retry_pending_restore(api) -> bool:
    """Try a carried-over restoration now. True when nothing is owed."""
    pending = _take_pending()
    if not pending:
        return True
    if _attempt_restore(api, pending):
        return True
    _remember_pending(pending)
    return False


class HudSession:
    """One hide/restore cycle with the two facts kept separate.

    ``hide_attempted``: a hide write was sent (it may have applied
    even if it raised).  ``hide_confirmed``: the write returned
    without error.  ``restored``: the full pre-hide flag set was
    written back.  ``pending``: values still owed after a failed
    restoration, for the caller / next session to carry over.
    """

    def __init__(self, api, keep_champion_bars: bool = False):
        self.api = api
        self.keep_champion_bars = keep_champion_bars
        self.saved: dict = {}
        self.hide_attempted = False
        self.hide_confirmed = False
        self.restored = False
        self.pending: dict = {}
        self.readback: dict = {}
        self.readback_wrong: list = []

    def hide(self) -> "HudSession":
        # Carry-over first: if a previous session could not restore,
        # put the HUD back before reading "before" values, otherwise
        # this session would save the hidden state as the original.
        # If it still fails, the pending originals win over whatever
        # the (possibly still hidden) render() reports now.
        carried = _take_pending()
        if carried and not _attempt_restore(self.api, carried):
            _remember_pending(carried)
        try:
            before = self.api.render()
        except Exception:
            before = {}
        self.saved = _full_saved(before)
        if carried:
            # Original pre-hide values are the truth to restore to,
            # whether or not the retry above just succeeded.
            self.saved.update(_full_saved(carried))
        self.hide_attempted = True
        # fix48: verify by read-back.  1610 showed every name+HP
        # bar although the default is OFF; a silently ignored
        # write must be detected and retried once, and the
        # confirmed state recorded, instead of logging success.
        self.readback = {}
        for _attempt in range(2):
            try:
                self.api.set_render(
                    **hide_values(self.keep_champion_bars))
            except Exception:
                self.hide_confirmed = False
                _remember_pending(self.saved)
                return self
            try:
                state = self.api.render()
            except Exception:
                state = None
            if isinstance(state, dict):
                self.readback = {k: state.get(k)
                                 for k in ALL_FLAGS}
            # fix53b (Gemini harsh review: HUD/cursor left in
            # frame): verify every reported flag, not only the
            # HP bars.  Any flag positively still visible
            # (interface/minimap/...) means the write was partly
            # ignored -> retry once, then report unconfirmed
            # instead of logging success.
            want = hide_values(self.keep_champion_bars)
            wrong = [k for k in ALL_FLAGS
                     if isinstance(self.readback.get(k), bool)
                     and self.readback[k] is not want[k]]
            self.readback_wrong = wrong
            if not wrong and any(
                    isinstance(self.readback.get(k), bool)
                    for k in ALL_FLAGS):
                self.hide_confirmed = True
                return self
            if not wrong:
                # Read-back unavailable (render failed / flag
                # absent or None): the write itself succeeded, so
                # keep the fix26 contract -- saved values cover
                # every flag and restoration still happens.  Only
                # a read-back that positively shows the wrong
                # value proves the write was ignored.
                self.hide_confirmed = True
                return self
        self.hide_confirmed = False
        _remember_pending(self.saved)
        return self

    def restore(self) -> bool:
        """Restore every flag; idempotent after success.

        Returns True when nothing is owed.  On failure the owed
        values stay in ``self.pending`` and in the module-level
        carry-over, so a later call can finish the job.
        """
        if self.restored:
            return True
        if not self.hide_attempted and not self.pending:
            self.restored = True
            return True
        owed = _full_saved(self.pending or self.saved)
        if _attempt_restore(self.api, owed):
            self.restored = True
            self.pending = {}
            # Drop any carry-over this restore just satisfied.
            with _pending_lock:
                for key in owed:
                    _pending_restore.pop(key, None)
            return True
        self.pending = owed
        _remember_pending(owed)
        return False

    def __enter__(self) -> "HudSession":
        return self.hide()

    def __exit__(self, exc_type, exc, tb) -> bool:
        # finally-equivalent: restoration is attempted even when the
        # body raised, and its failure never masks that exception.
        self.restore()
        return False


@contextmanager
def hidden_hud(api, keep_champion_bars: bool = False):
    """Hide the HUD for the block; always attempt restoration after.

    Yields the HudSession so callers can inspect hide_confirmed /
    restored / pending instead of guessing from a bare dict.
    """
    session = HudSession(api, keep_champion_bars)
    session.hide()
    try:
        yield session
    finally:
        session.restore()


def hide_hud(api, keep_champion_bars: bool = False) -> dict:
    """Hide the HUD; return the previous values for restoration.

    Sent once per filming session, not per frame, to keep Replay API
    load low.  The returned dict always covers every flag (unknown
    previous values default to visible).  Legacy contract: when the
    hide write itself fails this returns {} so filming continues --
    but the restoration is still recorded as pending carry-over, so
    a later restore_hud()/hide_hud() call finishes it even though
    the caller dropped the saved values.
    """
    session = HudSession(api, keep_champion_bars).hide()
    if not session.hide_confirmed:
        return {}
    return dict(session.saved)


def restore_hud(api, saved) -> dict:
    """Restore HUD values saved by hide_hud(); best effort.

    Always writes the full flag set: keys missing from ``saved``
    (partial dict) are restored to visible.  An empty/None ``saved``
    retries any pending carry-over instead of doing nothing.
    Returns {} when nothing is owed, or the still-owed values when
    restoration failed -- pass that dict to a later restore_hud()
    (it is also kept as module-level pending carry-over).
    """
    if saved:
        owed = _full_saved(saved)
        # Older carried-over originals win over a newer snapshot.
        owed.update(pending_restore())
    else:
        owed = pending_restore()
        if not owed:
            return {}
    if _attempt_restore(api, owed):
        with _pending_lock:
            for key in owed:
                _pending_restore.pop(key, None)
        return {}
    _remember_pending(owed)
    return dict(owed)
