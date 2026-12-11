"""HUD control for filming: hide the interface, keep champion HP bars.

Ported from the Trial's core/hud.py (reference only; the Trial itself
is unchanged).  Flag names are Replay API render properties, the same
ones the Lolnam Editor UI operates.  There is no enemy-only health
bar flag, so champion health bars stay visible for everyone while
every interface element (score, minimap, chat, frames, ...) hides.

Current values are saved before filming and restored afterwards.
A failure to change the HUD never stops filming.
"""
from __future__ import annotations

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


def hide_values(keep_champion_bars: bool = True) -> dict:
    """Render values that hide the HUD but keep champion HP bars."""
    vals = {k: False for k in INTERFACE_FLAGS + BAR_FLAGS + OTHER_FLAGS}
    if keep_champion_bars:
        vals["healthBarChampions"] = True
    return vals


def hide_hud(api, keep_champion_bars: bool = True) -> dict:
    """Hide the HUD; return the previous values for restoration.

    Sent once per filming session, not per frame, to keep Replay API
    load low.  On failure returns {} and filming continues.
    """
    try:
        before = api.render()
    except Exception:
        before = {}
    if not isinstance(before, dict):
        before = {}
    vals = hide_values(keep_champion_bars)
    saved = {k: before[k] for k in vals if k in before}
    try:
        api.set_render(**vals)
    except Exception:
        return {}
    return saved


def restore_hud(api, saved) -> None:
    """Restore HUD values saved by hide_hud(); best effort."""
    if not saved:
        return
    try:
        api.set_render(**saved)
    except Exception:
        pass
