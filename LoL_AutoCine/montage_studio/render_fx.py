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
* Skybox path is NOT changed by default: no skybox asset is
  bundled, and a guessed path can turn the sky black.  Sun
  direction (fix40, lolnam sunDirection keyframes) is nudged
  only part-way toward a modest direction when the client
  already reports it, keeping the original magnitude; callers
  may pass explicit ``extra`` values instead.  Both get the
  same save/restore.
* Fog/DOF/sun are keyframed per take (fix40): ``fx_keyframes``
  describes the time-varying values and ``apply_take(finale)``
  sends the finale state (slightly denser fog, wider DOF) for
  the finale take and the base state otherwise.  A failed
  per-take write disables further FX updates; filming and the
  final restore continue either way.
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

# Modest sun direction to lean toward (fix40): high and slightly
# side-on, so champion shading gains a gentle modelling light
# without turning the scene into backlight.  Only a fraction of
# the way from the client's current direction is applied, and
# the original magnitude is preserved.
MODEST_SUN_DIRECTION = {"x": -0.45, "y": 0.80, "z": 0.35}
SUN_BLEND_FRACTION = 0.25

# Finale take state (fix40): fog a little denser and DOF a
# little wider for the lingering last shot; still modest.
FINALE_FX = {
    "depthFogIntensity": 0.30,
    "heightFogIntensity": 0.16,
    "depthOfFieldCircle": 8.0,
}


def _blend_sun_direction(before_value):
    """Current sun direction leaned SUN_BLEND_FRACTION toward modest.

    Returns None when the reported value is not a usable
    non-zero vec3 (then nothing is sent)."""
    if not _valid_value("sunDirection", before_value):
        return None
    current = [float(before_value[axis]) for axis in ("x", "y", "z")]
    magnitude = math.sqrt(sum(v * v for v in current))
    if magnitude <= 0:
        return None
    target = [MODEST_SUN_DIRECTION[axis] for axis in ("x", "y", "z")]
    target_mag = math.sqrt(sum(v * v for v in target))
    blended = [
        (1.0 - SUN_BLEND_FRACTION) * (c / magnitude)
        + SUN_BLEND_FRACTION * (t / target_mag)
        for c, t in zip(current, target)]
    blended_mag = math.sqrt(sum(v * v for v in blended))
    if blended_mag <= 0:
        return None
    return {axis: blended[i] / blended_mag * magnitude
            for i, axis in enumerate(("x", "y", "z"))}


def fx_keyframes(start, end, finale=False) -> dict:
    """Time-varying fog/DOF/sun keyframes for one take (fix40).

    Same {time, value, blend} shape as the camera sequence
    channels.  A normal take holds the modest base values; the
    finale take eases fog denser and DOF wider over its last
    40% so the lingering shot gains atmosphere without a jump.
    Raises ValueError on a non-finite or empty window."""
    start = float(start)
    end = float(end)
    if not (math.isfinite(start) and math.isfinite(end)) or end <= start:
        raise ValueError(f"FXキー区間が不正です: {start}..{end}")
    base = {
        "depthFogIntensity": MODEST_FX["depthFogIntensity"],
        "heightFogIntensity": MODEST_FX["heightFogIntensity"],
        "depthOfFieldCircle": MODEST_FX["depthOfFieldCircle"],
    }
    channels = {}
    for key, value in base.items():
        if finale:
            ease_start = start + 0.6 * (end - start)
            channels[key] = [
                {"time": round(start, 6), "value": value,
                 "blend": "smoothStep"},
                {"time": round(ease_start, 6), "value": value,
                 "blend": "smoothStep"},
                {"time": round(end, 6), "value": FINALE_FX[key],
                 "blend": "smoothStep"},
            ]
        else:
            channels[key] = [
                {"time": round(start, 6), "value": value,
                 "blend": "smoothStep"},
                {"time": round(end, 6), "value": value,
                 "blend": "smoothStep"},
            ]
    sun = dict(MODEST_SUN_DIRECTION)
    channels["sunDirection"] = [
        {"time": round(start, 6), "value": dict(sun),
         "blend": "smoothStep"},
        {"time": round(end, 6),
         "value": dict(sun, x=sun["x"] + (0.08 if finale else 0.0)),
         "blend": "smoothStep"},
    ]
    return channels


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
    # fix40: modest sun direction by default, only when the
    # client already reports sunDirection; explicit extra wins.
    if "sunDirection" in before:
        blended_sun = _blend_sun_direction(before.get("sunDirection"))
        if blended_sun is not None:
            values["sunDirection"] = blended_sun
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
        self._take_finale = None
        self._take_updates_disabled = False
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

    def apply_take(self, finale=False) -> bool:
        """Send the per-take FX state (fix40 keyframe end state).

        Finale takes get FINALE_FX (denser fog, wider DOF);
        other takes get the modest base values back.  Only keys
        already applied are touched, redundant writes are
        skipped, and any failure disables further per-take
        updates without stopping filming or the final restore.
        Returns True when the requested state is in effect."""
        finale = bool(finale)
        if not self.applied or self._take_updates_disabled:
            return False
        if self._take_finale is finale:
            return True
        values = {}
        for key in FINALE_FX:
            if key in self.applied:
                values[key] = (FINALE_FX[key] if finale
                               else MODEST_FX[key])
        if not values:
            self._take_finale = finale
            return True
        try:
            self.api.set_render(**values)
        except Exception as exc:
            self._take_updates_disabled = True
            self.diagnostics["take_update_error"] = str(exc)
            return False
        self._take_finale = finale
        self.diagnostics["finale_fx"] = finale
        return True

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
