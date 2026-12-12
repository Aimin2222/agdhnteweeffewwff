"""Game-engine render FX for filming: subtle fog + depth of field.

fix36-E (research/gpu-effects-apps.md section 4.6): LeagueDirector /
lolnam drive depth fog, height fog, depth of field, skybox and sun
direction through the Replay API render properties; this app never
touched them.  This session applies a *modest* default look for the
filming session only and always restores the previous values.

Safety rules (filming must never stop or break over FX):

* A group is sent only when the client's own render() already
  reports that group's ``*Enabled`` flag -- an unknown/absent field
  means this client build does not expose it, so we guess nothing
  and film exactly as before.
* Skybox path and sun direction are validated/supported by
  core.replay_api but NOT changed by default: no skybox asset is
  bundled, and a guessed path can turn the sky black.  Callers may
  pass explicit ``extra`` values; they get the same save/restore.
* After writing, the enabled flags are read back.  Any write or
  readback failure restores the saved values and disables the FX
  for this session; filming continues either way.
* Restoration is attempted in a finally-equivalent path (context
  manager / explicit restore()) and a failed restoration is kept
  as pending carry-over for the next session, like hud.py.

NOT verified on the real machine yet (実機未検証): the field names
and types come from LeagueDirector's Render.fields and the Trial's
render_fx values, but how the current client renders these exact
numbers has not been seen.  ``diagnostics`` says so explicitly so
logs/QA never claim otherwise.
"""
from __future__ import annotations

import copy
import math
import threading
from contextlib import contextmanager

# Modest defaults, scaled from the Trial's fog/DOF values
# (depth fog 2500-5250, height fog 100-1400, DOF around the camera
# distance) but gentler: filming distance is ~950-1600 units, so
# the DOF focus band stays wide around the subject and only the
# far background softens.  Fog starts well behind the subject.
MODEST_FX = {
    "depthFogEnabled": True,
    "depthFogStart": 2800.0,
    "depthFogEnd": 6500.0,
    "depthFogIntensity": 0.18,
    "depthFogColor": {"r": 0.62, "g": 0.72, "b": 0.78, "a": 1.0},
    "heightFogEnabled": True,
    "heightFogStart": 100.0,
    "heightFogEnd": 1400.0,
    "heightFogIntensity": 0.10,
    "heightFogColor": {"r": 0.60, "g": 0.70, "b": 0.74, "a": 1.0},
    "depthOfFieldEnabled": True,
    "depthOfFieldDebug": False,
    "depthOfFieldCircle": 6.0,
    "depthOfFieldMid": 1250.0,
    "depthOfFieldWidth": 1000.0,
    "depthOfFieldNear": 450.0,
    "depthOfFieldFar": 3800.0,
}

# Group -> the Enabled flag whose presence in render() proves the
# client exposes the group.  Extra caller values (skyboxPath,
# sunDirection, ...) have no gate flag and are sent only when the
# client already reports that exact key.
_GROUPS = {
    "depthFog": "depthFogEnabled",
    "heightFog": "heightFogEnabled",
    "depthOfField": "depthOfFieldEnabled",
}

_pending_lock = threading.Lock()
_pending_restore: dict = {}


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _valid_value(key, value) -> bool:
    """Type/range check for one value we are about to send."""
    if key.endswith("Enabled") or key == "depthOfFieldDebug":
        return isinstance(value, bool)
    if key.endswith("Color"):
        return isinstance(value, dict) and all(
            _is_number(value.get(axis)) and 0.0 <= value[axis] <= 1.0
            for axis in ("r", "g", "b", "a"))
    if key == "sunDirection":
        return isinstance(value, dict) and all(
            _is_number(value.get(axis)) for axis in ("x", "y", "z"))
    if key == "skyboxPath":
        return isinstance(value, str) and bool(value.strip())
    if key.endswith("Intensity"):
        return _is_number(value) and 0.0 <= value <= 1.0
    if key == "depthOfFieldCircle":
        return _is_number(value) and 0.0 <= value <= 300.0
    return _is_number(value) and value >= 0.0


def modest_fx_values(before, extra=None) -> dict:
    """FX values to send, gated on what render() already reports.

    ``before`` is the client's current render dict.  Groups whose
    Enabled flag is absent (or not a bool) are skipped entirely;
    individual values failing validation are dropped.  ``extra``
    (e.g. skyboxPath / sunDirection) is included only for keys the
    client already reports.  Returns {} when nothing is safe to
    send -- the caller then films exactly as before.
    """
    if not isinstance(before, dict):
        return {}
    values = {}
    for prefix, gate in _GROUPS.items():
        if not isinstance(before.get(gate), bool):
            continue
        for key, value in MODEST_FX.items():
            if key.startswith(prefix) and _valid_value(key, value):
                values[key] = copy.deepcopy(value)
    for key, value in (extra or {}).items():
        if key in before and _valid_value(key, value):
            values[key] = copy.deepcopy(value)
    # Ordering sanity the client may rely on; drop a broken pair
    # rather than sending it.
    for start, end in (("depthFogStart", "depthFogEnd"),
                       ("heightFogStart", "heightFogEnd"),
                       ("depthOfFieldNear", "depthOfFieldFar")):
        if start in values and end in values \
                and not values[start] < values[end]:
            values.pop(start, None)
            values.pop(end, None)
    return values


def _saved_values(before, values) -> dict:
    """Originals to restore: reported values, Enabled defaults off."""
    saved = {}
    for key in values:
        if key in before and before[key] is not None:
            saved[key] = copy.deepcopy(before[key])
        elif key.endswith("Enabled"):
            saved[key] = False
    return saved


def _remember_pending(saved: dict) -> None:
    with _pending_lock:
        for key, value in saved.items():
            _pending_restore.setdefault(key, copy.deepcopy(value))


def _take_pending() -> dict:
    with _pending_lock:
        pending = copy.deepcopy(_pending_restore)
        _pending_restore.clear()
        return pending


def pending_restore() -> dict:
    """Copy of the carried-over restoration still owed, or {}."""
    with _pending_lock:
        return copy.deepcopy(_pending_restore)


def clear_pending_restore() -> None:
    """Explicitly abandon a carried-over restoration (tests / reset)."""
    with _pending_lock:
        _pending_restore.clear()


class RenderFxSession:
    """One apply/restore cycle; never raises out of apply/restore.

    ``diagnostics`` is a plain dict for logs/QA and is updated in
    place (restore outcome included), so a reference handed to a
    capture record reflects the final state.
    """

    def __init__(self, api, extra=None):
        self.api = api
        self.extra = dict(extra or {})
        self.saved: dict = {}
        self.applied: dict = {}
        self.attempted = False
        self.restored = False
        self.diagnostics = {
            "status": "not_applied",
            "fields": [],
            "restored": None,
            "unverified_on_real_machine": True,
            "note": "DOF/霧は実機未検証（LeagueDirectorの"
                    "renderフィールド定義に基づく控えめな既定値）",
            "reason": "",
        }

    def apply(self) -> "RenderFxSession":
        # Carry-over first, like hud.py: finish a previous failed
        # restoration before reading "before", so the FX state is
        # never saved as the original.
        carried = _take_pending()
        if carried:
            try:
                self.api.set_render(**carried)
            except Exception:
                _remember_pending(carried)
        try:
            before = self.api.render()
        except Exception as exc:
            self.diagnostics.update(
                status="disabled", reason=f"render読み取り失敗: {exc}")
            return self
        values = modest_fx_values(before, self.extra)
        if not values:
            self.diagnostics.update(
                status="disabled",
                reason="クライアントがDOF/霧フィールドを返さないため"
                       "従来通り撮影")
            return self
        self.saved = _saved_values(before, values)
        if carried:
            # Original pre-FX values win over a possibly still-FX
            # render() when the carry-over restore failed.
            for key, value in carried.items():
                if key in self.saved:
                    self.saved[key] = copy.deepcopy(value)
        self.attempted = True
        try:
            self.api.set_render(**values)
            after = self.api.render()
        except Exception as exc:
            self.diagnostics.update(
                status="disabled", reason=f"FX適用失敗のため無効化: {exc}")
            self.restore()
            return self
        # Readback verification: every Enabled flag we set must
        # read back as set; otherwise disable and restore.
        mismatched = [key for key, value in values.items()
                      if key.endswith("Enabled")
                      and isinstance(after, dict)
                      and after.get(key) is not value]
        if mismatched or not isinstance(after, dict):
            self.diagnostics.update(
                status="disabled",
                reason="FX読み戻し不一致のため無効化: "
                       + ",".join(mismatched or ["render応答不正"]))
            self.restore()
            return self
        self.applied = values
        self.diagnostics.update(status="applied",
                                fields=sorted(values), reason="")
        return self

    def restore(self) -> bool:
        """Restore saved originals; True when nothing is owed."""
        if self.restored:
            return True
        if not self.attempted and not self.saved:
            self.restored = True
            self.diagnostics["restored"] = True
            return True
        try:
            self.api.set_render(**copy.deepcopy(self.saved))
        except Exception as exc:
            _remember_pending(self.saved)
            self.diagnostics.update(
                restored=False, reason=f"FX復元失敗（次回再試行）: {exc}")
            return False
        self.restored = True
        self.diagnostics["restored"] = True
        with _pending_lock:
            for key in self.saved:
                _pending_restore.pop(key, None)
        return True

    def __enter__(self) -> "RenderFxSession":
        return self.apply()

    def __exit__(self, exc_type, exc, tb) -> bool:
        # Restoration is attempted even when filming raised, and
        # its failure never masks the original exception.
        self.restore()
        return False


@contextmanager
def filming_render_fx(api, extra=None):
    """Apply modest render FX for the block; always restore after."""
    session = RenderFxSession(api, extra=extra).apply()
    try:
        yield session
    finally:
        session.restore()
