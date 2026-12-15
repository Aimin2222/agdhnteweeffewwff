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
* Particles (fix41): the render schema does expose a boolean
  ``particles`` visibility flag (and
  ``simulateAllParticlesWhileOffScreen``), so on/off is
  possible when the client reports it.  lolnam's per-name
  particle preset (SHOW_ONLY / HIDE_SPECIFIC) is NOT a render
  field -- no name list exists in the render schema -- so
  name-level control cannot be done through the Replay API
  render settings and is not attempted.  Default is the safe
  side: particles are only forced back ON when the client
  reports them OFF (skill effects are part of the kill shot);
  hiding them needs an explicit ``particles=False``.
* Skybox rotation/offset and farClip (fix41) are untouched by
  default (no asset, and rotating the default sky can move a
  horizon seam into frame); explicit ``extra`` values are
  range-checked.  Only repairs are automatic: a reported
  skyboxRadius that is missing-sized (<=0 or <20) is set to
  100, a reported farClip under 6000 (closer than the filming
  distance itself) is raised to 6000, and a reported nearClip
  under 300 is raised to 300 (fix59 A3 object-erase: geometry
  within 300 units of the camera -- the tree/wall the camera
  is buried in, 1055 -- clips away instead of filling the
  frame; the kill-time distance floor is 700+, so the subject
  itself is never inside the erased shell).  All gated on the
  client reporting the field, all restored afterwards.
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

fix66 note: momentary skill emphasis (selective glow x2,
saturation, background desat, hit-stop) is deliberately NOT
done here.  Render properties are per-take state with
save/restore; writing them per kill would fight the sequence
capture, risk a visible pop if a write lands a frame late, and
leave FX state behind on failure.  Background separation at
filming time stays the modest constant fog/DOF below; the
momentary part lives in presentation.py's impact envelope,
where it is frame-exact and smooth.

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
    "depthFogIntensity": 0.08,  # fix46: fog/haze/glow triple-stack cut
    # fix63 janetto warmth: fog colour was blue-grey
    # (b>r), the exact cast the grade work kept fighting;
    # the LTK FINALE reference measures R/B 1.16 with warm
    # haze.  Same intensity, warm-neutral colour only.
    "depthFogColor": {"r": 0.72, "g": 0.65, "b": 0.55, "a": 1.0},
    "heightFogEnabled": False,  # fix46: one fog layer cut
    "heightFogStart": 100.0,
    "heightFogEnd": 1400.0,
    "heightFogIntensity": 0.0,  # fix46 layer cut
    "heightFogColor": {"r": 0.70, "g": 0.63, "b": 0.54, "a": 1.0},
    "depthOfFieldEnabled": True,
    "depthOfFieldDebug": False,
    "depthOfFieldCircle": 2.5,  # fix46: was 6.0, edges melted
    "depthOfFieldMid": 1500.0,  # fix59: follows narrow-FOV longer distance
    "depthOfFieldWidth": 1900.0,  # fix46 wider band; fix59 scaled with distance
    "depthOfFieldNear": 600.0,  # fix59: scaled with distance
    "depthOfFieldFar": 4500.0,  # fix59: scaled with distance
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
    # fix72 (Qwen fog/DOF strengthening, scaled to existing
    # schema; Qwen 0.25/0.15/width0.3 keys do not exist here
    # and fix62 keeps fog/DOF off while filming anyway).
    "depthFogIntensity": 0.18,
    "heightFogIntensity": 0.0,
    "depthOfFieldCircle": 4.0,
}

# fix41: boolean visibility fields in the render schema.
# ``particles`` is the only one touched by default (forced ON
# when reported OFF); the rest are explicit-extra only, so a
# caller can never hide characters/environment by accident
# through the modest defaults.
PARTICLE_BOOL_FIELDS = ("particles",
                        "simulateAllParticlesWhileOffScreen")
VISIBILITY_BOOL_FIELDS = PARTICLE_BOOL_FIELDS + (
    "environment", "characters", "banners", "champions",
    "minions", "fogOfWar")

# fix41 modest clip/skybox repairs (see module docstring).
# fix59 A3: nearClip 90 -> 300 (object-erase).  Filming
# distance is ~950-1600 units and the fix59 kill-time floor
# is 700+, so a 300 near shell erases foreground geometry the
# camera sits inside without ever reaching the subject; a
# farClip under 6000 would clip the subject's own backdrop.
NEAR_CLIP_MODEST = 300.0
FAR_CLIP_MINIMUM = 6000.0
SKYBOX_RADIUS_MODEST = 100.0
SKYBOX_RADIUS_MINIMUM = 20.0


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
    if key.endswith("Enabled") or key == "depthOfFieldDebug" \
            or key in VISIBILITY_BOOL_FIELDS:
        return isinstance(value, bool)
    if key == "skyboxRotation":
        return _is_number(value) and -360.0 <= value <= 360.0
    if key == "skyboxOffset":
        return _is_number(value) and -1000.0 <= value <= 1000.0
    if key == "skyboxRadius":
        return _is_number(value) and 0.0 < value <= 10000.0
    if key == "nearClip":
        # Cap at the object-erase shell, well under the
        # 700+ kill-time filming distance: an explicit extra
        # must never clip the subject itself.
        return _is_number(value) and 0.0 < value <= NEAR_CLIP_MODEST
    if key == "farClip":
        return _is_number(value) and 0.0 < value <= 1000000.0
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


def modest_fx_values(before, extra=None, particles=None) -> dict:
    """FX values to send, gated on what render() already reports.

    ``before`` is the client's current render dict.  Groups whose
    Enabled flag is absent (or not a bool) are skipped entirely;
    individual values failing validation are dropped.  ``extra``
    (e.g. skyboxPath / sunDirection) is included only for keys the
    client already reports.  ``particles`` (fix41): None (the
    default) only forces particles back ON when reported OFF;
    True forces ON, False hides them -- either way only when
    the client reports the boolean flag.  Returns {} when
    nothing is safe to send -- the caller then films exactly
    as before.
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
    # fix41 particles: safe-side default (see docstring).
    if isinstance(before.get("particles"), bool):
        if particles is None:
            if before["particles"] is False:
                values["particles"] = True
        elif isinstance(particles, bool) \
                and before["particles"] is not particles:
            values["particles"] = particles
    # fix41 clip/skybox repairs, only for reported numbers.
    # Rotation/offset stay untouched without an explicit extra.
    # fix59 A3: any reported nearClip under 300 is raised to
    # the object-erase shell (restore/readback unchanged: the
    # original is saved and restored like every other field,
    # and numeric clip values stay exempt from readback
    # mismatch disabling in RenderFxSession.apply).
    near = before.get("nearClip")
    if _is_number(near) and 0.0 <= near < NEAR_CLIP_MODEST:
        values["nearClip"] = NEAR_CLIP_MODEST
    far = before.get("farClip")
    if _is_number(far) and 0.0 < far < FAR_CLIP_MINIMUM:
        values["farClip"] = FAR_CLIP_MINIMUM
    radius = before.get("skyboxRadius")
    if _is_number(radius) and radius < SKYBOX_RADIUS_MINIMUM:
        values["skyboxRadius"] = SKYBOX_RADIUS_MODEST
    for key, value in (extra or {}).items():
        if value is None:
            # fix62: explicit None removes a default (e.g.
            # sunDirection off while isolating flicker).
            values.pop(key, None)
        elif key in before and _valid_value(key, value):
            values[key] = copy.deepcopy(value)
    # Ordering sanity the client may rely on; drop a broken pair
    # rather than sending it.  near/far are checked against the
    # effective pair (sent value or reported value), so an extra
    # nearClip beyond the client's farClip is dropped too.
    for start, end in (("depthFogStart", "depthFogEnd"),
                       ("heightFogStart", "heightFogEnd"),
                       ("depthOfFieldNear", "depthOfFieldFar")):
        if start in values and end in values \
                and not values[start] < values[end]:
            values.pop(start, None)
            values.pop(end, None)
    eff_near = values.get("nearClip", before.get("nearClip"))
    eff_far = values.get("farClip", before.get("farClip"))
    if _is_number(eff_near) and _is_number(eff_far) \
            and not eff_near < eff_far:
        values.pop("nearClip", None)
        values.pop("farClip", None)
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

    def __init__(self, api, extra=None, particles=None):
        self.api = api
        self.extra = dict(extra or {})
        # fix41: None = safe side (force ON only when reported
        # OFF); False hides particles for this session.
        self.particles = particles if isinstance(particles, bool) \
            else None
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
            # fix41: on/off only; per-name particle control has
            # no render field and is not attempted.
            "particle_name_control": "unsupported_no_render_field",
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
        values = modest_fx_values(before, self.extra,
                                  particles=self.particles)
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
        # Readback verification: every boolean flag we set
        # (Enabled groups, particles/visibility) must read back
        # as set; otherwise disable and restore.  Numeric
        # clip/skybox values are not readback-checked: a client
        # may legitimately clamp them, and disabling all FX
        # over a clamped nearClip would lose the fog/DOF too.
        mismatched = [key for key, value in values.items()
                      if isinstance(value, bool)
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
        if self.applied.get("depthFogEnabled") is False:
            # fix62: FX disabled for filming; no per-take writes.
            self._take_finale = finale
            return True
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
def filming_render_fx(api, extra=None, particles=None):
    """Apply modest render FX for the block; always restore after."""
    session = RenderFxSession(api, extra=extra,
                              particles=particles).apply()
    try:
        yield session
    finally:
        session.restore()
