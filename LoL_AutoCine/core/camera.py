# -*- coding: utf-8 -*-
"""カメラ演出 v1.2。選択プレイヤーを追従し、キル周辺で 再生速度・FOV・距離・角度 を滑らかに動かす。

スタイル
  third_cinema / third : 自動カメラ・三人称 (対象を追従、キャラの斜め上後方・低めの角度)。キル周辺で寄り+ローアングル+スロー
  cinema / follow      : 一人称（FPS）風 (標準カメラと同じ視線のまま距離だけ調整)
  cinema_top / top     : 手動カメラ・上からの視点 (LoL標準カメラ。FOVでズーム)。最も安全
どのスタイルも「最初に固定したプレイヤー」を追従し、1秒ごとに追従設定を再送して外れを防ぐ。

座標系を推測しない設計:
  1. 手動カメラ(top)で対象を追従させ、標準カメラ位置 C と回転 R を読む  2. 一人称（FPS、オフセット0）でキャラ位置 P を読む
  3. v = C - P (キャラ→標準カメラ)。一人称（FPS）風は offset = v x 係数、回転は R のまま
  4. 自動カメラ・三人称は「R の俯角成分(= v の仰角と一致する成分)」だけを差し替える。水平方向は v と同じ向き。
  5. 読み戻して検証 (位置が想定通りか / 地面より十分上か)。ダメなら手動カメラ（上からの視点）へ自動で切替
曲線は純関数 (テスト可能)。急変を避けるため smoothstep のみ使用。
"""
from __future__ import annotations
import math
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, ClassVar

from .players import Player, norm
from .replay_api import ReplayAPI, ReplayApiError
from .camera_clock import SmoothReplayClock
from .camera_tuning import target_center_rotation, live_framing_policy
import json

INTENSITY = {"natural": 0.6, "standard": 1.0, "strong": 1.4}
INTENSITY_JP = {"natural": "自然め", "standard": "標準", "strong": "強め"}

# Display names follow the LoL replay screen wording: 手動カメラ
# (manual camera, top view) / 自動カメラ (automatic camera following
# the target) / 一人称（FPS）.  Internal style keys are unchanged.
STYLES = {
    "third_cinema": "自動カメラ・三人称シネマ (対象を追従、斜め後ろ・寄り＋ローアングル＋スロー)",
    "third": "自動カメラ・三人称 (対象を追従のみ)",
    "geo_aim": "自動カメラ・三人称 (座標で対象を追う・実験用)",
    "cinema": "一人称（FPS）風シネマ (対象を追従、ドリーイン＋スロー)",
    "fps": "一人称（FPS）カメラ (対象を追従、高さ補正)",
    "orbit": "自動カメラ・回り込み (実験的)",
    "lolnam_cinema": "自動カメラ・三人称シネマ (自動で回り込む)",
    "follow": "一人称（FPS）風 (対象を追従のみ)",
    "cinema_top": "手動カメラ・上からの視点シネマ (対象を追従、ズーム＋スロー・安全)",
    "top": "手動カメラ・上からの視点 (対象を追従のみ・安全)",
}
THIRD_STYLES = ("third_cinema", "third", "lolnam_cinema", "geo_aim")
FPS_STYLES = ("cinema", "follow", "fps", "lolnam_cinema") + THIRD_STYLES
CINEMA_STYLES = ("cinema", "cinema_top", "third_cinema", "lolnam_cinema", "geo_aim")

BASE_FOV = 60.0
ZERO = {"x": 0.0, "y": 0.0, "z": 0.0}

# --- Smoothness: latency prediction + low-pass filter (2026-12-11) ---
# The jerk Aimin sees is not the send rate: it is the *variance* of
# Replay API latency (measured max waits 25-45ms).  A pose computed
# for time t only reaches the screen one latency later, so the
# camera trails the plan and then jumps when a slow call lands.
# Two coupled fixes, both pure functions:
#   1. Prediction: evaluate the plan pose at t + lead, where lead
#      is the recently observed API latency, capped so a latency
#      spike can never fling the camera ahead of the action.  The
#      offset is target-relative (engine TargetLock follows the
#      champion), so predicting the analytic pose trajectory is
#      exactly predicting where the camera must be when the write
#      lands; no champion-position estimate is needed.
#   2. Low-pass (EMA) filter on the sent offset/rotation/FOV with
#      a slightly longer time constant than before.  Because the
#      offset is target-relative, this filter only smooths the
#      orbit move itself -- it cannot make target tracking lag.
#      Prediction (1) cancels the filter's group delay.
PREDICT_LEAD_CAP_SECONDS = 0.060

# --- Janetto-style descent + wider framing (2026-12-11) ---
# Aimin: the switch between the recording's top view and the low
# 3D camera jumps, and the 3D framing is too tight.  Measured on
# PC: the recording/manual top camera sits at about 56 degrees
# elevation and ~2260 units from the champion (height 1912,
# horizontal offset 1289 in the CAMERA_QA log), while the filmed
# camera used to start at ~31 degrees / ~950 units -- a 25-degree
# angle change in one cut.  The filmed shot now STARTS near the
# recording's overhead angle (52 degrees, 1.5x distance) and
# descends/closes slowly over the whole shot (janetto: high
# overhead -> low third-person, one continuous move), so the
# cutaway boundary is a crossfade between similar angles, not a
# jump.  Only montage capture carries scene keyframes, so the
# descent is gated on them and legacy Trial shots are unchanged.
# fix58: gentler descent (was 52deg/1.5x); stacked with the
# other distance multipliers it made the subject tiny at shot
# start and produced a sudden mid-shot zoom jump (PC 1013).
DESCENT_START_ELEVATION = 44.0
DESCENT_START_DIST_FACTOR = 1.15
# Fixed-auto (montage capture) FOV bonus: base 60 narrowed to
# ~57.6 at the kill cue was too tight (subject at the frame
# edge); +8 degrees keeps the champion and the fight in frame.
FIXED_AUTO_FOV_BONUS = 8.0


def descent_elevation(u: float, end_elevation: float) -> float:
    """Elevation along the descent: 44deg at u=0 -> end at u=1.

    Quintic ease, so the descent starts and ends with zero
    angular velocity (no visible start/stop jerk)."""
    u = max(0.0, min(1.0, float(u)))
    return end_elevation + (DESCENT_START_ELEVATION - end_elevation) * (1.0 - _ease5(u))


def descent_dist_factor(u: float) -> float:
    """Distance multiplier along the descent: 1.15x -> 1.0x."""
    u = max(0.0, min(1.0, float(u)))
    return 1.0 + (DESCENT_START_DIST_FACTOR - 1.0) * (1.0 - _ease5(u))
OFFSET_FILTER_TAU = 0.130
ROTATION_FILTER_TAU = 0.110
FOV_FILTER_TAU = 0.100


def predict_lead_seconds(recent_latency_ms: float) -> float:
    """How far ahead of the clock to evaluate the camera pose.

    recent_latency_ms is the EMA of observed set_render durations
    (0 before the first call).  Non-finite/negative input means no
    prediction; the cap keeps a spike from overshooting.
    """
    try:
        ms = float(recent_latency_ms)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(ms) or ms <= 0.0:
        return 0.0
    return min(PREDICT_LEAD_CAP_SECONDS, ms / 1000.0)


def ema_alpha(dt: float, tau: float) -> float:
    """Frame-rate independent EMA coefficient for time constant tau."""
    if dt <= 0.0 or tau <= 0.0:
        return 1.0
    return 1.0 - math.exp(-dt / tau)


def ema_step(previous: float, target: float, dt: float, tau: float) -> float:
    """One low-pass step; a step input reaches 63% in tau seconds."""
    return previous + (target - previous) * ema_alpha(dt, tau)


# --- Critically damped pose filter (fix36) ---
# An EMA's velocity jumps the moment the target velocity changes
# (cue window edges, scene-key joins), and that jump is exactly
# the remaining "gaku" in conventional filming.  A critically
# damped second-order filter has continuous velocity and no
# overshoot.  smooth_time is its low-frequency group delay, so
# the director evaluates the plan FILTER_LEAD_SECONDS ahead to
# cancel most of that delay: stronger smoothing without the
# kill-moment dolly/orbit arriving late.
OFFSET_SMOOTH_TIME = 0.24
ROTATION_SMOOTH_TIME = 0.20
FOV_SMOOTH_TIME = 0.18
FILTER_LEAD_SECONDS = 0.12


def critically_damped_step(value: float, velocity: float,
                           target: float, dt: float,
                           smooth_time: float) -> tuple:
    """Exact critically-damped step toward a held target.

    Returns (new_value, new_velocity).  Frame-rate independent
    (analytic solution), velocity-continuous, never overshoots
    a step input."""
    if dt <= 0.0 or smooth_time <= 0.0:
        return float(target), 0.0
    omega = 2.0 / smooth_time
    decay = math.exp(-omega * dt)
    offset = value - target
    slope = velocity + omega * offset
    new_value = target + (offset + slope * dt) * decay
    new_velocity = (velocity - omega * slope * dt) * decay
    return new_value, new_velocity


def _hermite(a: float, b: float, ta: float, tb: float, u: float) -> float:
    """2点間を滑らかにつなぐHermite補間。"""
    u = max(0.0, min(1.0, u))
    u2, u3 = u * u, u * u * u
    h00 = 2*u3 - 3*u2 + 1
    h10 = u3 - 2*u2 + u
    h01 = -2*u3 + 3*u2
    h11 = u3 - u2
    return h00*a + h10*ta + h01*b + h11*tb


def _ease5(x: float) -> float:
    """開始/終了を滑らかにするquintic ease-in/out。"""
    x = max(0.0, min(1.0, x))
    return x*x*x*(x*(x*6.0 - 15.0) + 10.0)


def _motion_params(profile: str, intensity: float, multi: int) -> tuple[float, float, float]:
    """Lolnam風自動カメラの (回り込み角, ドリー%, ローアングル角) を返す。"""
    p = profile or "cinematic"
    if p == "auto":
        p = "dynamic" if multi >= 2 else "cinematic"
    base = {
        "smooth": (8.0, 2.0, 5.0),
        "cinematic": (16.0, 5.0, 8.0),
        "dynamic": (25.0, 8.0, 11.0),
    }.get(p, (16.0, 5.0, 8.0))
    gain = max(0.75, min(1.35, 0.75 + 0.25 * max(0.0, intensity)))
    if multi >= 3:
        gain *= 1.08
    return base[0] * gain, base[1] * gain, base[2] * gain
CAMERA_SIDE_CHOICES = {'auto': '自動（対象のチーム）', 'blue': 'ブルー側基準', 'red': 'レッド側基準'}


def side_yaw_for(team: str, preference: str = 'auto') -> float:
    """Return side-aware orbit offset without changing calibrated TargetLock axes.

    LoL's standard rear direction is mirrored for the opposing team; camera
    position and look rotation must receive the SAME 180 degree yaw delta.
    Manual overrides are useful for unusual replay shots / older recordings.
    """
    setting = str(preference).lower()
    if setting not in CAMERA_SIDE_CHOICES:
        setting = 'auto'
    is_red = setting == 'red' or (setting == 'auto' and str(team).upper() in ('CHAOS', 'RED'))
    return 180.0 if is_red else 0.0


# v5.10.13 requests a provisional +192° rear heading for RED, based on
# external footage. This is a side profile, not an extra flip in the rig.
# Position and look rotation share it; Windows framing needs confirmation.
# Manual blue/red overrides retain the explicit 0°/180° choices.
SIDE_THIRD_PROFILES = {
    'ORDER': dict(yaw=-12.0, elevation=37.0, distance=1060.0),
    'CHAOS': dict(yaw=192.0, elevation=42.0, distance=1170.0),
}

# Live five-mode profiles are independent, not aliases of a mutable side preset.
LIVE_MODE_PROFILES = {
    ("ORDER", "third"): (-12.0, 37.0, 1060.0),
    ("ORDER", "third_cinema"): (-12.0, 37.0, 1060.0),
    ("ORDER", "fps"): (0.0, 37.0, 1060.0),
    ("ORDER", "lolnam_cinema"): (-12.0, 37.0, 1060.0),
    ("ORDER", "geo_aim"): (-12.0, 37.0, 1060.0),
    ("CHAOS", "third"): (192.0, 42.0, 1170.0),
    ("CHAOS", "third_cinema"): (192.0, 42.0, 1170.0),
    ("CHAOS", "fps"): (192.0, 42.0, 1170.0),
    ("CHAOS", "lolnam_cinema"): (192.0, 42.0, 1170.0),
    ("CHAOS", "geo_aim"): (192.0, 42.0, 1170.0),
}


def live_side_profile(team: str, choice: str = 'auto', *, style: str | None = None) -> dict:
    """Calibrated per-side safe rear view, with manual heading overrides."""
    team = 'CHAOS' if str(team).upper() in ('CHAOS', 'RED') else 'ORDER'
    values = LIVE_MODE_PROFILES.get((team, style))
    profile = (dict(zip(('yaw', 'elevation', 'distance'), values)) if values is not None
               else dict(SIDE_THIRD_PROFILES[team]))
    if choice in ('blue', 'red'):
        profile['yaw'] = side_yaw_for(team, choice)
    return profile


MIN_CLEARANCE = 350.0     # FPS風: 地面(キャラ位置)よりカメラが最低これだけ上
MIN_CAM_HEIGHT = 450.0    # fix59: was 300 (inside tree-canopy height, 1055 bury); 三人称: 常にこの高さ以上
HEARTBEAT = 1.0           # 追従設定の再送間隔(秒)
TRY_TPS = __import__("os").environ.get("AUTOCINE_TRY_TPS", "0") == "1"

# 一度成功した三人称リグの「回転軸」をプロセス内で保持する。
# Replay API は seek/再生直後に cameraRotation の返却が不安定な場合があり、
# プレビューでは成功したのに録画開始時だけ FPS 判定へ落ちることがあるため。
_TPS_CALIBRATION = {}
_TPS_STABLE_ROTATIONS = {}


def clear_tps_calibration(selection_name: str | None = None, *, preserve_rotation: bool = False) -> None:
    """Forget cached 3rd-person rig data.

    Re-selecting the same camera preset repeatedly can leave Replay API in a
    stale pitch-sign state on some replays. Allow the UI to explicitly reset
    cached rig calibration without touching the rest of the camera pipeline.
    """
    if selection_name is None:
        _TPS_CALIBRATION.clear()
        if not preserve_rotation:
            _TPS_STABLE_ROTATIONS.clear()
        return
    target = str(selection_name or '')
    doomed = [key for key in list(_TPS_CALIBRATION) if key and str(key[0]) == target]
    for key in doomed:
        _TPS_CALIBRATION.pop(key, None)
    if not preserve_rotation:
        for key in list(_TPS_STABLE_ROTATIONS):
            if key[0] == target:
                _TPS_STABLE_ROTATIONS.pop(key, None)


def stabilize_non_pitch_rotation(current, cached, pitch_axis, log=lambda _m: None):
    """Reject an abrupt 180-degree roll/yaw returned after switching view twice.

    Preserve the last *successful* non-pitch axes only when the current Replay
    API reading differs by more than 110 degrees. Pitch continues to use the
    calibrated side-specific formula, not an extra negative sign.
    """
    if not isinstance(current, dict) or not isinstance(cached, dict):
        return current
    result = dict(current)
    for axis in ("x", "y", "z"):
        if axis == pitch_axis or axis not in cached or axis not in current:
            continue
        try:
            previous = float(cached[axis])
            incoming = float(current[axis])
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(previous) or not math.isfinite(incoming):
            continue
        difference = (incoming - previous + 180.0) % 360.0 - 180.0
        if abs(difference) >= 110.0:
            result[axis] = cached[axis]
            log(f"カメラ診断: {axis}軸の突然の{difference:.0f}度回転を回避（前回の安定値を使用）")
    return result


def smoothstep(x: float) -> float:
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def window(t: float, a: float, b: float, c: float, d: float) -> float:
    """a->b で 0->1、b->c は 1 維持、c->d で 1->0 の台形(smoothstep)。"""
    if t <= a or t >= d:
        return 0.0
    if t < b:
        return smoothstep((t - a) / (b - a))
    if t <= c:
        return 1.0
    return 1.0 - smoothstep((t - c) / (d - c))


def _vec(d) -> Optional[tuple]:
    try:
        value = (float(d["x"]), float(d["y"]), float(d["z"]))
        return value if all(math.isfinite(v) for v in value) else None
    except Exception:
        return None


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _len(a) -> float:
    return math.sqrt(a[0] ** 2 + a[1] ** 2 + a[2] ** 2)


def _pitch_calibration(rot: dict, phi_top: float) -> tuple[str | None, bool]:
    """Find a plausible Replay API pitch axis without making up coordinates.

    Replay cameras can describe elevation from the horizontal or angle from
    the vertical. Check *both* conventions and remember which one was used;
    otherwise a real 3rd-person rig gets silently misclassified as FPS.
    Reject large deviations instead of guessing a random axis.
    """
    best_axis, best_complement, best_distance = None, False, 15.0
    for axis in ("x", "y", "z"):
        try:
            measured = abs(float(rot[axis]))
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(measured) or measured > 90:
            continue
        for complementary, expected in ((False, phi_top), (True, 90.0 - phi_top)):
            deviation = abs(measured - expected)
            if deviation < best_distance:
                best_axis, best_complement, best_distance = axis, complementary, deviation
    return best_axis, best_complement


def _pitch_axis(rot: dict, phi_top: float) -> Optional[str]:
    """Backward-compatible axis-only helper for old test/plug-in code."""
    return _pitch_calibration(rot, phi_top)[0]


@dataclass
class RigInfo:
    mode: str = "top"                 # 実際に使われたモード (fps / top)
    P: Optional[tuple] = None
    v: Optional[tuple] = None
    rot: Optional[dict] = None
    note: str = ""
    fell_back: bool = False
    third: bool = False               # 三人称リグが有効
    pitch_axis: str = ""
    pitch_sign: float = -1.0
    h: tuple = (0.0, -1.0)         # 水平方向の単位ベクトル (x, z): キャラ→カメラ
    pitch_complement: bool = False # APIピッチ角を垂直方向から測るときだけTrue


@dataclass
class CameraPlan:
    style: str = "cinema"
    intensity: float = 1.0
    kill_time: float = 0.0
    kill_times: tuple = ()              # マルチキルの各イベント時刻
    base_fov: float = BASE_FOV
    dist_scale: float = 0.8
    rig: Optional[RigInfo] = None
    third_elev: float = 28.0          # 三人称の仰角(度)
    third_dist: float = 950.0         # 三人称のキャラまでの距離
    third_yaw: float = 0.0            # 三人称の水平回転角。0=現在の基準方向、+右回り/-左回り
    motion_arc: float = 0.0           # Lolnam風の自動回り込み最大角
    motion_dolly: float = 0.0          # Lolnam風の追加ドリー量(%)
    motion_profile: str = "cinematic" # smooth / cinematic / dynamic / auto
    height: float = 0.0                # FPS系の安全高さ補正
    sel_name: str = ""
    scene_keyframes: tuple = ()       # append to preserve legacy positional fields
    smart_composition: bool = False   # optional visibility-safe framing
    smart_impact: float = 0.0         # optional kill-time speed envelope
    side_yaw: float = 0.0            # v5.10.5: side-aware orbit bias; calibrated rig unchanged
    team: str = "ORDER"             # appended: preserve old positional arguments
    camera_control_mode: ClassVar[str | None] = None  # runtime-only; preserve positional ABI

    @staticmethod
    def _keyframe_channel(frames, left_idx: int, key: str, local_t: float) -> float:
        """Shape-preserving cubic for three or more keyframes (continuous velocity).

        Smoothstep at each pair used to set the velocity to zero at *every*
        marker. This produced visible stops in an otherwise continuous orbit.
        Interior slopes use harmonic interpolation, avoiding overshoot.
        """
        def slope(i):
            if i <= 0 or i >= len(frames) - 1:
                return 0.0   # ease at shot boundaries
            a, b, c = frames[i-1], frames[i], frames[i+1]
            d0 = (b[key] - a[key]) / max(0.001, b['time'] - a['time'])
            d1 = (c[key] - b[key]) / max(0.001, c['time'] - b['time'])
            if d0 * d1 <= 0.0:
                return 0.0
            h0, h1 = b['time'] - a['time'], c['time'] - b['time']
            w0, w1 = 2.0*h1 + h0, h1 + 2.0*h0
            return (w0 + w1) / (w0/d0 + w1/d1)

        a, b = frames[left_idx], frames[left_idx + 1]
        h = b['time'] - a['time']
        u = max(0.0, min(1.0, (local_t - a['time']) / max(0.001, h)))
        if len(frames) == 2:
            return a[key] + (b[key] - a[key]) * smoothstep(u)
        return _hermite(a[key], b[key], h*slope(left_idx), h*slope(left_idx + 1), u)

    def keyframe_values(self, t: float) -> tuple[float, float, float]:
        """Get smooth (yaw degrees, zoom %, FOV degrees) from validated shot markers."""
        frames = self.scene_keyframes
        if not frames or self.style not in THIRD_STYLES:
            return (0.0, 0.0, 0.0)
        local_t = t - self.kill_time
        if local_t <= frames[0]['time']:
            mark = frames[0]
            return (mark['yaw'], mark['zoom'], mark['fov'])
        if local_t >= frames[-1]['time']:
            mark = frames[-1]
            return (mark['yaw'], mark['zoom'], mark['fov'])
        for i, (left, right) in enumerate(zip(frames, frames[1:])):
            if left['time'] <= local_t <= right['time']:
                return tuple(self._keyframe_channel(frames, i, ch, local_t)
                             for ch in ('yaw', 'zoom', 'fov'))
        return (0.0, 0.0, 0.0)

    def _cue(self, t: float, span=(-2.0, -0.4, 0.4, 1.8)) -> float:
        ks = tuple(self.kill_times) or (self.kill_time,)
        a, b, c, d = span
        return max((window(t, k+a, k+b, k+c, k+d) for k in ks), default=0.0)

    def speed_at(self, t: float) -> float:
        # Montage capture contract is 1x (capture_bridge declares
        # playback_speed=1.0 and the shot timeline is fixed): the
        # lolnam slow envelope stretched the filmed wall-clock
        # duration (+1.887s on a 6.383s finale, PC 2026-12-11),
        # truncated the production, and made the filmed footage
        # drift behind the recording timeline.  Slow motion is a
        # Trial-clip effect; it must not run in fixed_auto.
        if self.camera_control_mode in ("fixed_auto", "full_auto"):
            return 1.0
        if self.style not in CINEMA_STYLES:
            return 1.0
        w = self._cue(t, (-1.6, -0.5, 0.3, 1.8))
        slow = 1.0 - 0.5 * min(1.0, self.intensity)
        slow = max(0.35, slow - 0.1 * max(0.0, self.intensity - 1.0))
        speed = 1.0 + (slow - 1.0) * w
        if self.smart_impact > 0.001:
            # Audio/video durations are still determined by the Replay API;
            # change playback speed only inside the pre-existing cinematic cue.
            speed *= 1.0 - 0.16 * min(1.0, self.smart_impact) * w
            return max(0.40, speed)
        return speed

    def fov_at(self, t: float) -> float:
        base = self._base_fov_at(t)
        if self.camera_control_mode in ("fixed_auto", "full_auto"):
            if not math.isfinite(base):
                base = BASE_FOV
            # fix58: sequence path overrides via instance attr
            # fov_bonus=2 (make_camera_plan); conventional keeps +8.
            bonus = getattr(self, "fov_bonus", FIXED_AUTO_FOV_BONUS)
            base = max(32.0, min(100.0, base + bonus))
            if self.camera_control_mode == "full_auto" and len(self.kill_times) >= 2:
                base = max(BASE_FOV, base)  # multi-kill: never punch into a narrow FOV
        if not self.scene_keyframes or self.style not in THIRD_STYLES:
            return base
        value = max(32.0, min(100.0, base + self.keyframe_values(t)[2]))
        if self.camera_control_mode == "full_auto" and len(self.kill_times) >= 2:
            value = max(BASE_FOV, value)
        return value

    def _base_fov_at(self, t: float) -> float:
        w = self._cue(t, (-2.0, -0.4, 0.4, 1.8))
        if self.style == "cinema_top":
            return self.base_fov - 7.0 * self.intensity * w
        if self.style == "cinema":
            return self.base_fov - 3.0 * self.intensity * w
        if self.style == "third_cinema":
            return self.base_fov - 4.0 * self.intensity * w
        if self.style == "lolnam_cinema":
            ks = tuple(self.kill_times) or (self.kill_time,)
            impact = max((_ease5(max(0.0, min(1.0, 1.0 - abs(t-k) / 0.65))) for k in ks), default=0.0)
            multi_wide = 2.5 * max(0, len(ks)-1) * w
            return self.base_fov - 4.0 * self.intensity * w + 1.5 * impact + multi_wide
        return self.base_fov

    def scale_at(self, t: float) -> float:
        s0 = self.dist_scale
        if self.style != "cinema":
            return s0
        w = self._cue(t, (-2.0, -0.4, 0.4, 1.8))
        return max(0.22, s0 * (1.0 - 0.42 * min(1.3, self.intensity) * w))

    def _director_gain(self) -> float:
        value = getattr(self, "_auto_director_strength", None)
        if value is None:
            return 1.0
        value = float(value)
        if not math.isfinite(value):
            raise ValueError("Invalid automatic director strength")
        return max(0.0, min(1.5, value))

    def _descent_u(self, t: float):
        """Shot progress 0..1 for the descent, or None.

        Only montage capture carries scene keyframes (the shot
        window); without them there is no defined shot start to
        descend from, so legacy behaviour is kept."""
        if not self.scene_keyframes:
            return None
        ks = tuple(self.kill_times) or (self.kill_time,)
        start, length = self._orbit_window(ks)
        if length <= 0:
            return None
        return max(0.0, min(1.0, (t - start) / length))

    def third_pose_at(self, t: float) -> tuple:
        """確定版Orbitの三人称カメラ。キャラクターを中心に水平公転。"""
        if self.style in ("third", "third_cinema", "geo_aim"):
            """三人称: (オフセット, 仰角deg)。シネマではキル周辺で寄りつつローアングル。常に MIN_CAM_HEIGHT 以上。"""
            w = 0.0
            if self.style == "third_cinema":
                k = self.kill_time
                w = window(t, k - 2.0, k - 0.4, k + 0.4, k + 1.8)
            a = min(1.3, self.intensity)
            elev = self.third_elev - 9.0 * a * w
            dist = self.third_dist * (1.0 - 0.30 * a * w * self._director_gain())
            if self.team in ("CHAOS", "RED") and self.style == "third_cinema":
                # RED QA #2: kill became an extreme close-up; keep combat visible.
                dist = max(dist, self.third_dist * 0.92)
            sin_e = max(math.sin(math.radians(max(20.0, elev))), MIN_CAM_HEIGHT / max(dist, 1.0))  # fix59: elev floor 10->20
            sin_e = min(0.98, sin_e)
            e = math.asin(sin_e)
            hx, hz = self.rig.h if self.rig else (0.0, -1.0)
            # TRUE ORBIT: キャラクターを中心に「キャラ→カメラ」の水平位置ベクトルを
            # x-z平面で回転させる。これはカメラ自身をその場で回すのではなく、
            # カメラがキャラの周囲を公転する動き。Yは高さとして固定する。
            extra_yaw, zoom, _ = self.keyframe_values(t)
            dist *= max(0.7, min(1.3, 1.0 - zoom / 100.0))
            dist *= max(0.87, min(1.30, float(getattr(self, "_live_dist_factor", 1.0))))
            # BLUE #6 is cropped at the top. Allow breathing room only in
            # normal third, not in approved geo_aim or RED cinema presets.
            if (self.style == "third" and self.team not in ("CHAOS", "RED")
                    and getattr(self, "_live_blue_pulled_back", False)):
                dist *= 1.26
            if self.smart_composition:
                # Conservatively raise/back out of terrain; image-space player
                # recognition cannot be guaranteed by Replay API coordinates.
                dist = max(dist, self.third_dist * 0.98)
                e = max(e, math.radians(38.0))
            u = self._descent_u(t)
            if u is not None:
                e = math.radians(descent_elevation(u, math.degrees(e)))
                dist *= descent_dist_factor(u)
            sin_e = max(math.sin(e), MIN_CAM_HEIGHT / max(dist, 1.0))
            sin_e = min(0.98, sin_e)
            e = math.asin(sin_e)
            user_yaw = self._third_heading(t)
            orbit = math.radians(user_yaw)
            c, s = math.cos(orbit), math.sin(orbit)
            rhx = hx * c - hz * s
            rhz = hx * s + hz * c
            return ((rhx * dist * math.cos(e), dist * sin_e, rhz * dist * math.cos(e)), math.degrees(e))
        return self._lolnam_pose_at(t)

    def _lolnam_pose_at(self, t: float) -> tuple:
        """三人称の位置オフセットと仰角。Lolnam風ではキャラ中心Orbitを自動化する。"""
        ks = tuple(self.kill_times) or (self.kill_time,)
        multi = max(1, len(ks))
        cue = max((window(t, k-2.0, k-0.4, k+0.4, k+1.8) for k in ks), default=0.0)
        impact = max((_ease5(max(0.0, min(1.0, 1.0 - abs(t-k) / 0.70))) for k in ks), default=0.0)
        a = min(1.3, self.intensity)

        if self.style == "lolnam_cinema":
            auto_arc, dolly, low = _motion_params(self.motion_profile, self.intensity, multi)
            arc = float(self.motion_arc or auto_arc)
            # キル前に開始→インパクトで最大→終了で基準へ戻る。
            # 回り込みはショット全体（キーフレーム区間）に広げる:
            # 長いフィナーレの余韻では角速度が下がり、じゃねっとさん
            # 風のゆっくりした回り込みになる。
            _start, _length = self._orbit_window(ks)
            u = max(0.0, min(1.0, (t - _start) / _length))
            arc_wave = math.sin(math.pi * _ease5(u))
            orbit_delta = self._lolnam_orbit(t)
            close_amount = (0.30 * a + dolly / 100.0) * impact * self._director_gain()
            wide_amount = (0.045 * max(0, multi-1)) * cue
            dist_factor = max(0.52, 1.0 - close_amount + min(0.16, wide_amount))
            if self.team in ("CHAOS", "RED"):
                # RED QA #4: protagonist disappears at maximum dolly-in.
                dist_factor = max(0.92, dist_factor)
                orbit_delta = max(-10.0, min(10.0, orbit_delta))
            dist = self.third_dist * dist_factor
            low_total = 9.0 * a + low * 0.55
            elev = self.third_elev - low_total * max(cue, impact * 0.9)
            if multi >= 2:
                elev += 4.0 * cue
        else:
            w = cue if self.style == "third_cinema" else 0.0
            elev = self.third_elev - 9.0 * a * w
            dist = self.third_dist * (1.0 - 0.30 * a * w * self._director_gain())
            orbit_delta = 0.0

        extra_yaw, zoom, _ = self.keyframe_values(t)
        dist *= max(0.7, min(1.3, 1.0 - zoom / 100.0))
        dist *= max(0.87, min(1.30, float(getattr(self, "_live_dist_factor", 1.0))))
        elev = max(20.0, min(58.0, elev))  # fix59: elev clamp floor 12->20 (anti-bury)
        if self.smart_composition:
            dist = max(dist, self.third_dist * 0.88)
            elev = max(elev, 34.0)
            # Avoid whipping the camera around terrain during a kill.
            orbit_delta = max(-22.0, min(22.0, orbit_delta))
        u = self._descent_u(t)
        if u is not None:
            elev = descent_elevation(u, elev)
            dist *= descent_dist_factor(u)
        sin_e = max(math.sin(math.radians(elev)), MIN_CAM_HEIGHT / max(dist, 1.0))
        sin_e = min(0.98, sin_e)
        eang = math.asin(sin_e)
        hx, hz = self.rig.h if self.rig else (0.0, -1.0)
        yaw = math.radians(self._third_heading(t, orbit_delta))
        rhx = hx * math.cos(yaw) - hz * math.sin(yaw)
        rhz = hx * math.sin(yaw) + hz * math.cos(yaw)
        return ((rhx * dist * math.cos(eang), dist * sin_e, rhz * dist * math.cos(eang)), math.degrees(eang))

    def offset_at(self, t: float) -> tuple:
        if self.camera_control_mode not in ("fixed_auto", "full_auto"):
            return self._base_offset_at(t)
        try:
            if self.style == "orbit" and self.rig is not None and self.rig.mode == "fps":
                # Old experimental Orbit had radius=0 outside the cue and never
                # aimed at its target. Keep a real target-relative orbit radius.
                yaw = math.radians(self.side_yaw + self.third_yaw +
                                   35.0 * self._cue(t) * self._director_gain())
                hx, hz = self.rig.h or (0.0, -1.0)
                distance = max(950.0, float(self.third_dist))
                elevation = math.radians(max(31.0, min(58.0, self.third_elev)))
                pose = ((hx*math.cos(yaw)-hz*math.sin(yaw))*distance*math.cos(elevation),
                        max(MIN_CAM_HEIGHT, distance*math.sin(elevation)),
                        (hx*math.sin(yaw)+hz*math.cos(yaw))*distance*math.cos(elevation))
            else:
                pose = self._base_offset_at(t)
            if self.rig is not None and self.rig.mode == "fps":
                if len(pose) != 3 or not all(math.isfinite(float(v)) for v in pose) or math.hypot(pose[0], pose[2]) < 1.0:
                    raise ValueError("Invalid target-relative pose")
                # Keep the existing pitch guard's interval geometrically true.
                horizontal = math.hypot(pose[0], pose[2])
                pose = (pose[0], max(horizontal*math.tan(math.radians(20.0)),  # fix59: pitch guard 14->20
                                    min(horizontal*math.tan(math.radians(72.0)), pose[1])), pose[2])
            return pose
        except (ValueError, TypeError, OverflowError):
            # A numeric failure cannot reuse stale absolute player coordinates.
            # The rig remains attached: conservative relative rear shot only.
            reason = "invalid_pose_safe_relative_offset"
            if getattr(self, "_numeric_fallback_reason", None) != reason:
                getattr(self, "_decision_log", lambda _m: None)("SMART_CAMERA_FALLBACK " + json.dumps({"reason": reason, "visual_qa_pass": False}))
            self._numeric_fallback_reason = reason
            return (0.0, 650.0, -1050.0)

    def _base_offset_at(self, t: float) -> tuple:
        if self.style == "orbit":
            ks = tuple(self.kill_times) or (self.kill_time,)
            k = min(ks, key=lambda kk: abs(t - kk))
            w = window(t, k - 2.5, k - 1.0, k + 1.0, k + 2.5)
            a = smoothstep((t - (k - 2.5)) / 5.0)
            ang = math.radians(150.0 * min(1.3, self.intensity)) * a
            r = 450.0 * w
            return (r * math.cos(ang), self.height, r * math.sin(ang))
        if self.rig is None or self.rig.mode != "fps":
            return (0.0, self.height, 0.0)
        if self.rig.third:
            return self.third_pose_at(t)[0]
        if self.style == "fps" and getattr(self, "_live_fps_recenter", False):
            # The original FPS camera reused the absolute top-camera delta,
            # which on BLUE #8 can aim entirely at the map edge. Build a
            # camera offset around the locked player, exactly like the
            # calibrated follow cameras, while retaining the FPS label/controls.
            x, y, z = self.third_pose_at(t)[0]
            back = max(1.0, min(1.65, float(getattr(self, "_live_fps_back", 1.0))))
            pose = (x * back, y * back + self.height, z * back)  # keep height independent of automatic pullback
            heading = float(getattr(self, "_live_fps_side_heading", 0.0))
            if heading:
                radians = math.radians(heading)
                c, si = math.cos(radians), math.sin(radians)
                return (pose[0]*c - pose[2]*si, pose[1],
                        pose[0]*si + pose[2]*c)
            return pose
        if self.rig.v is None:
            return (0.0, self.height, 0.0)
        s = self.scale_at(t)
        if self.style == 'fps' and str(self.team).upper() in ('CHAOS', 'RED'):
            s *= .76  # received RED-only FPS composition adjustment
        if self.style == "fps" and getattr(self, "_live_fps_recenter", False):
            # BLUE #8 observed a 2,900-unit rear offset with no player in
            # frame. Pull this single style toward the locked target, then
            # point at the target in rotation_at(). RED #3 remains wider.
            s *= (0.54 if self.team not in ("CHAOS", "RED") else 0.89)
        return (self.rig.v[0] * s, self.rig.v[1] * s + self.height, self.rig.v[2] * s)

    def _live_geo_look(self, t: float) -> Optional[dict]:
        """Historical BLUE axis layout retained for legacy direct callers.

        The third_cinema and Lolnam styles still differ in position, FOV,
        orbit curve and zoom. Only the screen-facing rotation is shared in
        their old BLUE opt-in path. Live jobs now use _live_engine_target_lock
        and bypass this swapped layout, based on the Windows QA evidence.
        """
        if self.rig is None or not self.rig.third:
            return None
        x, y, z = self.third_pose_at(t)[0]
        horizontal = math.hypot(x, z)
        if horizontal < 1.0:
            return None
        return {"x": math.degrees(math.atan2(y, horizontal)),
                "y": math.degrees(math.atan2(-x, -z)) % 360.0,
                "z": 0.0}

    def rotation_at(self, t: float) -> Optional[dict]:
        """Optional side+mode-only composition corrections on a stable base."""
        if self.camera_control_mode in ("fixed_auto", "full_auto") and self.rig is not None and self.rig.mode == "fps":
            return target_center_rotation(self.offset_at(t))
        rot = self._raw_rotation_at(t)
        if rot is None:
            return None
        adjustment = getattr(self, "_live_angle_bias", {})
        if not adjustment:
            return rot
        corrected = dict(rot)
        for axis in ("x", "y", "z"):
            if axis in adjustment:
                corrected[axis] = float(corrected.get(axis, 0.0)) + float(adjustment[axis])
        return corrected

    def _raw_rotation_at(self, t: float) -> Optional[dict]:
        """確定版Orbitの三人称視線。カメラ位置の公転と同じ基準。"""
        if (getattr(self, "_live_engine_target_lock", False)
                and self.rig is not None and self.rig.mode == "fps"):
            # Derived from the SAME position used for capture, not a preset
            # heading interpreted as pitch or a cached Z axis interpreted as yaw.
            return target_center_rotation(self.offset_at(t))
        if self.style == "fps" and getattr(self, "_live_fps_recenter", False):
            if self.rig is None or self.rig.v is None:
                return None
            if self.team in ("CHAOS", "RED"):
                if getattr(self, "_live_red_target_center", False):
                    try:
                        return target_center_rotation(self.offset_at(t))
                    except (TypeError, ValueError, OverflowError):
                        return None
                # Use the actual target-relative position, including independent
                # height and pullback, while preserving manual 0/180 headings.
                dx, dy, dz = self.offset_at(t)
                horizontal = math.hypot(dx, dz)
                if horizontal < 1.0:
                    return None
                look_down = math.degrees(math.atan2(dy, horizontal))
                return {"x": -float(getattr(self, "_live_fps_side_heading", self.side_yaw or 192.0)),
                        "y": max(18.0, min(52.0, look_down + 3.0)), "z": 0.0}
            x, y, z = self.offset_at(t)
            horizontal = math.hypot(x, z)
            if horizontal < 1.0:
                return None
            return {"x": math.degrees(math.atan2(y, horizontal)),
                    "y": math.degrees(math.atan2(-x, -z)) % 360.0,
                    "z": 0.0}
        if (self.style in ("third", "third_cinema", "lolnam_cinema")
                and self.team not in ("CHAOS", "RED")
                and getattr(self, "_live_blue_geo_look", False)):
            return self._live_geo_look(t)
        if self.style == "geo_aim":
            if self.rig is None or not self.rig.third:
                return None
            x, y, z = self.third_pose_at(t)[0]
            horizontal = math.hypot(x, z)
            if horizontal < 1.0:
                return None
            if getattr(self, "_camera_axis_safety", False) and self.team in ("CHAOS", "RED"):
                # Windows QA #5 used Y=200deg and showed the sky. RED's good
                # third_cinema and Lolnam shots both use X=heading, Y=elevation,
                # Z=0 instead. The previous geographic formula swapped them.
                yaw = -self._third_heading(t)
                pitch = max(18.0, min(58.0, self.third_pose_at(t)[1]))
                return {"x": yaw, "y": pitch, "z": 0.0}
            # Preserve the BLUE #10 framing which was visually approved.
            return {"x": math.degrees(math.atan2(y,horizontal)),
                    "y": math.degrees(math.atan2(-x,-z)) % 360.0,
                    "z": 0.0}
        if self.style in ("third", "third_cinema"):
            if self.rig is None or not self.rig.third or not self.rig.rot or not self.rig.pitch_axis:
                return None
            if (self.style == "third" and self.team in ("CHAOS", "RED")
                    and getattr(self, "_live_red_target_center", False)):
                # RED auto only: position and facing use the same vector.
                try:
                    return target_center_rotation(self.third_pose_at(t)[0])
                except (TypeError, ValueError, OverflowError):
                    return None
            if self.style == "third" and getattr(self, "_camera_axis_safety", False):
                # Windows QA #1 and #6 saw a spurious X pitch calibration.
                # It drove yaw through Z=-184deg (roll/inversion) and used a
                # camera-to-player baseline 7–8k units away. Calibration for
                # good shots #2/#7/#9 uses X yaw, Y pitch, Z=0; use that
                # engine-axis convention just for the broken normal preset.
                return {"x": -self._third_heading(t),
                        "y": max(18.0, min(58.0, self.third_pose_at(t)[1])),
                        "z": 0.0}
            rot = dict(self.rig.rot)
            elev = self.third_pose_at(t)[1]
            pitch = self.rig.pitch_sign * (
                90.0 - elev if self.rig.pitch_complement else elev)
            # Preserve the calibrated vertical sign for RED too. Horizontal
            # rotation does not imply a pitch inversion. Keep the existing
            # RED-normal safety limit scoped to this mode only.
            if self.style == "third" and 90.0 < abs(self.side_yaw) % 360.0 < 270.0:
                pitch = max(-80.0, min(80.0, pitch))
            rot[self.rig.pitch_axis] = pitch

            # TRUE ORBITの視線。カメラ位置を回しただけでは横を向くため、
            # 同じ軌道角だけ水平Yawも回して、常にキャラクター中心へ向ける。
            # pitch軸以外の水平回転軸はReplay APIの既存キャリブレーション規則を使用。
            yaw_axis = {"x": "z", "y": "x", "z": "y"}.get(self.rig.pitch_axis, "x")
            try:
                base_yaw = float(self.rig.rot.get(yaw_axis, 0.0))
            except Exception:
                base_yaw = 0.0
            # Position AND look direction must rotate by the same side delta.
            # Without side_yaw the red-side shot faces away from the target.
            yaw_delta = -self._third_heading(t)
            rot[yaw_axis] = base_yaw + yaw_delta
            return rot
        return self._lolnam_rotation_at(t)

    def _third_heading(self, t, orbit_delta=0.0):
        # Clamp extra shot motion, never the explicit BLUE/RED base heading.
        # New fixed mode never clips an explicit 90/180-degree user Orbit.
        # Only automatic/keyframe motion is bounded, not the base viewpoint.
        explicit = float(self.third_yaw) if self.camera_control_mode in ("fixed_auto", "full_auto") else 0.0
        motion = float(self.third_yaw) - explicit + self.keyframe_values(t)[0] + orbit_delta
        if self.smart_composition:
            motion = max(-55.0, min(55.0, motion))
        if self.style in ("third", "third_cinema") and (self.kill_times or self.kill_time > 0):
            # Default kill_time=0 carries no event; retain manual cardinal views.
            # Gentle kill-event reframing in the calibrated local coordinate
            # system; never add an unconditional extra RED 180-degree flip.
            ks=tuple(self.kill_times) or (self.kill_time,)
            cue=max((window(t,k-1.8,k-.6,k+.4,k+1.5) for k in ks),default=0.)
            # A 180° BLUE/RED base heading already mirrors the entire orbit.
            # Applying an extra opposite sign here breaks that geometry and
            # introduces asymmetry exactly at the kill event.
            nudge = 7.0 if self.style == "third" else 4.0
            motion += nudge * cue
        if self.smart_composition:
            # Clamp the FINAL motion including kill cue. This prevents the
            # supplemental nudge bypassing the safe ±55° bound.
            motion = max(-55.0, min(55.0, motion))
        return self.side_yaw + explicit + motion + (8.0 if getattr(self, "_live_red_normal_reframe", False) else 0.0)

    def _orbit_window(self, ks):
        """Orbit (start, length) in match seconds.

        With scene keyframes the orbit spans the whole shot (their
        times are relative to the first kill), so a long finale tail
        orbits slowly instead of finishing in the old fixed 4s.
        Without keyframes the legacy kill-2s..kill+2s window stays.
        """
        frames = self.scene_keyframes or ()
        if frames:
            begin = float(frames[0].get("time", -2.0))
            finish = float(frames[-1].get("time", 2.0))
            if finish - begin >= 1.0:
                return min(ks) + begin, finish - begin
        return min(ks) - 2.0, 4.0

    def _lolnam_orbit(self, t):
        if self.style != 'lolnam_cinema':
            return 0.0
        ks = tuple(self.kill_times) or (self.kill_time,)
        auto_arc, _, _ = _motion_params(self.motion_profile, self.intensity, max(1, len(ks)))
        arc = float(self.motion_arc if getattr(self, "_auto_director_strength", None) is not None
                    else self.motion_arc or auto_arc)
        start, length = self._orbit_window(ks)
        u = max(0.0, min(1.0, (t - start) / length))
        orbit = arc * math.sin(math.pi * _ease5(u))
        return max(-22.0, min(22.0, orbit)) if self.smart_composition else orbit

    def _lolnam_rotation_at(self, t: float) -> Optional[dict]:
        if self.rig is None or not self.rig.third or not self.rig.rot or not self.rig.pitch_axis:
            return None
        rot = dict(self.rig.rot)
        elevation = self.third_pose_at(t)[1]
        rot[self.rig.pitch_axis] = self.rig.pitch_sign * (
            90.0 - elevation if self.rig.pitch_complement else elevation)

        # Orbitは「カメラを回す」のではなく「キャラを中心にカメラが回る」。
        # そのためカメラ位置を回した分だけ水平Yawも同じだけ回し、
        # 常に被写体を中心へ向ける。pitch軸以外のうち、従来の水平回転に
        # 使う軸を固定対応させる。
        yaw_axis = {"x": "z", "y": "x", "z": "y"}.get(self.rig.pitch_axis, "x")
        try:
            base_yaw = float(rot.get(yaw_axis, 0.0))
        except Exception:
            base_yaw = 0.0
        yaw_delta = self._third_heading(t, self._lolnam_orbit(t))
        rot[yaw_axis] = base_yaw - yaw_delta
        return rot


def _soft_cap(delta: float, cap: float) -> float:
    """tanh soft cap: identity for small deltas, asymptote cap.

    A hard clamp makes velocity drop discontinuously to the cap
    speed; the soft cap bends into it, so the guard itself does
    not become a jerk source."""
    if cap <= 0:
        return 0.0
    ratio = delta / cap
    return cap * math.tanh(ratio)


def limit_camera_post(target: dict, previous: dict | None, elapsed: float,
                      *, slow_api: bool) -> dict:
    """Bound per-request camera jumps (screen-motion safety guard).

    This is not a new camera coordinate system.  TargetLock /
    calibrated offsets / player attachment remain unchanged; we
    only constrain FOV, offset and Euler angles relative to the
    last sent pose.  First frame / heartbeat (no previous pose)
    pass through unmodified.

    fix36: the guard now also runs on fast APIs with generous
    caps, so a single teleporting pose (plan kink, clock resync)
    is bent into a fast-but-continuous move instead of a jump
    frame; on a slow API the caps tighten to the previous
    values.  Caps are soft (tanh) so hitting them does not
    itself step the velocity."""
    if not previous:
        return target
    dt = max(0.016, min(0.35, float(elapsed)))
    fov_rate, offset_rate, rot_rate = (
        (22.0, 420.0, 42.0) if slow_api else (45.0, 900.0, 90.0))
    result = dict(target)
    if 'fieldOfView' in target and 'fieldOfView' in previous:
        before = float(previous['fieldOfView'])
        result['fieldOfView'] = before + _soft_cap(
            float(target['fieldOfView']) - before, fov_rate * dt)
    if 'selectionOffset' in target and 'selectionOffset' in previous:
        new, old = target['selectionOffset'], previous['selectionOffset']
        delta = {key: float(new[key]) - float(old[key]) for key in ('x', 'y', 'z')}
        distance = math.sqrt(sum(value * value for value in delta.values()))
        if distance > 0:
            capped = _soft_cap(distance, offset_rate * dt)
            fraction = capped / distance
            result['selectionOffset'] = {
                key: float(old[key]) + delta[key] * fraction
                for key in ('x', 'y', 'z')}
    if 'cameraRotation' in target and 'cameraRotation' in previous:
        old, new = previous['cameraRotation'], target['cameraRotation']
        values = {}
        for key, angle in new.items():
            if key not in old:
                values[key] = angle
            else:
                prior = float(old[key])
                angle_delta = (float(angle) - prior + 180.0) % 360.0 - 180.0
                values[key] = prior + _soft_cap(angle_delta, rot_rate * dt)
        result['cameraRotation'] = values
    return result


class CameraDirector:
    """録画/プレビュー中のカメラを滑らかに制御するDirector。

    重要なのは「144Hzで計算すること」と「Replay APIへ144回/秒HTTPを投げること」を分離すること。
    Replay APIはHTTPなので、毎フレーム playback GET + render POST を行うとネットワーク待ちで
    キル付近ほどガクつく。そこで内部モーションは144Hz、Replay APIへの書き込みは60Hzに制限し、
    再生時刻はローカルのmonotonic時計で補間しながら0.25秒ごとに実時間へ同期する。
    """

    def __init__(self, api: ReplayAPI, plan: CameraPlan, hz: float = 144.0, api_hz: float = 60.0):
        self.api, self.plan = api, plan
        self.hz = max(60.0, float(hz))
        self.api_hz = max(30.0, min(60.0, float(api_hz)))
        self.dt = 1.0 / self.hz
        self.api_dt = 1.0 / self.api_hz
        self._adaptive_api_dt = self.api_dt
        self._smooth_fov = None
        self._smooth_offset = None
        self._smooth_rot = None
        # Critically-damped filter velocities (fix36).
        self._smooth_fov_vel = 0.0
        self._smooth_offset_vel = (0.0, 0.0, 0.0)
        self._smooth_rot_vel = {}
        self._stop = threading.Event()
        self._th: Optional[threading.Thread] = None
        # fix26: every start/stop bumps the generation.  A worker from
        # an older generation (e.g. stuck in a slow API call while
        # stop()+start() already happened) must never write again.
        self._generation = 0
        self._state_lock = threading.Lock()
        self._started = False
        self._speed_restored = True
        self.consecutive_errors = 0
        self.errors = 0
        self.min_cam_height: Optional[float] = None
        self.heartbeats = 0
        self.max_clock_drift = 0.0
        self.max_api_latency_ms = 0.0
        self.api_slow_calls = 0
        self.api_calls = 0
        self._playback_t0 = 0.0
        self._wall_t0 = 0.0
        self._last_sync = 0.0
        self._last_api_send = 0.0
        self._last_speed = None
        self._sent_speed = None
        self._last_heartbeat = 0.0
        self._last_speed_send = 0.0
        self._last_render_body = None  # last actual API pose, not unsent 144Hz value
        self._last_render_at = 0.0
        self._recent_render_ms = 0.0
        # Camera smoothness diagnostics (Aimin 2026-12-12): one
        # bounded sample per successful API write, summarised by
        # diagnostics() into the production diagnostics JSON.
        self._diag_samples = []

    # Backoff between failed worker iterations: 50ms doubling to a
    # 1s cap, so a dead API / broken plan can never spin at 144Hz.
    _BACKOFF_BASE = 0.05
    _BACKOFF_CAP = 1.0

    def _reset_smoothing(self) -> None:
        self._smooth_fov = self._smooth_offset = self._smooth_rot = None
        self._smooth_fov_vel = 0.0
        self._smooth_offset_vel = (0.0, 0.0, 0.0)
        self._smooth_rot_vel = {}

    def _is_current(self, generation: int, stop_event) -> bool:
        return not stop_event.is_set() \
            and generation == self._generation

    def start(self) -> None:
        # Restarting is supported: invalidate any previous worker
        # (even one still stuck in an API call) before starting anew.
        # The old code never cleared _stop, so stop()->start() left
        # the new thread exiting immediately.
        with self._state_lock:
            self._generation += 1
            generation = self._generation
            self._stop.set()
            stop_event = threading.Event()
            self._stop = stop_event
            previous = self._th
        if previous is not None and previous.is_alive() \
                and previous is not threading.current_thread():
            previous.join(timeout=0.5)
        try:
            pb = self.api.playback()
            start_time = pb.get("time", 0.0) if isinstance(pb, dict) else None
            if not isinstance(start_time, (int, float)) \
                    or isinstance(start_time, bool) \
                    or not math.isfinite(start_time):
                raise ReplayApiError("playback time is not a finite number")
            self._playback_t0 = float(start_time)
        except Exception:
            try:
                kill_time = float(self.plan.kill_time)
            except Exception:
                kill_time = 0.0
            if not math.isfinite(kill_time):
                kill_time = 0.0
            self._playback_t0 = kill_time - 0.001
        self._clock = SmoothReplayClock(self._playback_t0)
        self._wall_t0 = time.perf_counter()
        self._last_sync = self._wall_t0
        self._last_api_send = 0.0
        self._last_heartbeat = 0.0
        self._last_speed_send = 0.0
        self._last_render_body = None
        self._last_render_at = 0.0
        self._recent_render_ms = 0.0
        self._diag_samples = []
        self._adaptive_api_dt = self.api_dt
        self._reset_smoothing()
        self._last_speed = None
        self._sent_speed = None
        self.consecutive_errors = 0
        self._started = True
        self._speed_restored = False
        self._th = threading.Thread(
            target=self._run, args=(generation, stop_event), daemon=True)
        self._th.start()

    def _record_diag(self, body, interval, api_ms, speed) -> None:
        """One diagnostics sample per successful API write."""
        try:
            prev = self._last_render_body or {}
            offset_delta = None
            cur_off = body.get("selectionOffset") or {}
            prev_off = prev.get("selectionOffset") or {}
            if cur_off and prev_off:
                offset_delta = math.sqrt(sum(
                    (float(cur_off[k]) - float(prev_off[k])) ** 2
                    for k in ("x", "y", "z")
                    if k in cur_off and k in prev_off))
            yaw_delta = None
            cur_rot = body.get("cameraRotation") or {}
            prev_rot = prev.get("cameraRotation") or {}
            if "x" in cur_rot and "x" in prev_rot:
                yaw_delta = (float(cur_rot["x"]) - float(prev_rot["x"])
                             + 180.0) % 360.0 - 180.0
            sample = {
                "interval_ms": round(interval * 1000.0, 3)
                if interval else None,
                "latency_ms": round(api_ms, 3),
                "offset_delta": round(offset_delta, 3)
                if offset_delta is not None else None,
                "yaw_delta_degrees": round(yaw_delta, 5)
                if yaw_delta is not None else None,
                "angular_speed_deg_per_sec": round(
                    abs(yaw_delta) / interval, 4)
                if yaw_delta is not None and interval > 0 else None,
                "speed": round(float(speed), 4)
                if isinstance(speed, (int, float))
                and math.isfinite(speed) else None,
            }
            if len(self._diag_samples) < 20000:
                self._diag_samples.append(sample)
        except Exception:
            pass  # diagnostics must never break filming

    def diagnostics(self) -> dict:
        """Raw samples + counters for the diagnostics JSON."""
        return {
            "samples": list(self._diag_samples),
            "api_calls": self.api_calls,
            "api_slow_calls": self.api_slow_calls,
            "errors": self.errors,
            "heartbeats": self.heartbeats,
            "max_api_latency_ms": round(self.max_api_latency_ms, 3),
            "max_clock_drift": round(self.max_clock_drift, 6),
        }

    def stop(self) -> None:
        """Stop the worker and restore playback speed to 1x.

        The generation bump invalidates a worker that outlives the
        join timeout, so it cannot re-apply slow motion after the
        1x restore below.  Speed restoration is best effort but is
        retried by a later stop() if the write failed.
        """
        with self._state_lock:
            self._generation += 1
            self._stop.set()
            thread = self._th
        if thread is not None \
                and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        if self._started and not self._speed_restored:
            try:
                self.api.set_playback(speed=1.0)
            except Exception:
                pass  # _speed_restored stays False: next stop retries
            else:
                self._speed_restored = True
                self._sent_speed = 1.0

    def _estimate_time(self, now: float) -> float:
        return self._playback_t0 + (now - self._wall_t0) * (self._last_speed if self._last_speed not in (None, 0) else 1.0)

    def _run(self, generation: int, stop_event) -> None:
        next_tick = time.perf_counter()
        last_now = next_tick
        current_speed = 1.0
        clock = self._clock
        while self._is_current(generation, stop_event):
            now = time.perf_counter()
            try:
                # HTTPS playback observations never modify camera time in steps.
                # Only a real external seek resets the continuous clock.
                if self._last_sync <= 0.0 or now - self._last_sync >= 0.50:
                    # A sync failure propagates to the outer handler:
                    # continuing to write poses against a dead API at
                    # 60Hz is exactly the retry storm backoff prevents.
                    pb = self.api.playback()
                    if not self._is_current(generation, stop_event):
                        return
                    observed = pb.get("time", clock.time) \
                        if isinstance(pb, dict) else None
                    if not isinstance(observed, (int, float)) \
                            or isinstance(observed, bool) \
                            or not math.isfinite(observed):
                        raise ReplayApiError(
                            "playback time is not a finite number")
                    if clock.observe(observed):
                        # A seek is exceptional: avoid interpolating across a cut.
                        self._reset_smoothing()
                        self._last_render_body = None
                    self.max_clock_drift = max(self.max_clock_drift, abs(clock.drift))
                    self._last_sync = time.perf_counter()
                # Include HTTP latency rather than dropping it from the clock.
                now = time.perf_counter()
                real_dt = max(0.0, min(0.25, now - last_now))
                last_now = now
                t = clock.advance(real_dt, current_speed)
                plan, rig = self.plan, self.plan.rig
                target_speed = float(plan.speed_at(t))
                if not math.isfinite(target_speed) or target_speed <= 0:
                    raise ValueError(f"plan speed is not positive/finite: {target_speed!r}")
                speed_alpha = 1.0 - math.exp(-real_dt / 0.12)
                current_speed += (target_speed - current_speed) * speed_alpha
                if not self._is_current(generation, stop_event):
                    return
                self._last_speed = current_speed

                body = {}
                # Prediction: pose for when this write will land,
                # not for now (see predict_lead_seconds), plus
                # FILTER_LEAD_SECONDS cancelling most of the
                # critically-damped filter's group delay so the
                # stronger smoothing does not make the kill-moment
                # move arrive late.  Playback speed stays on the
                # real clock above.
                t_pose = (t + predict_lead_seconds(self._recent_render_ms)
                          + FILTER_LEAD_SECONDS)
                if plan.style in CINEMA_STYLES or plan.camera_control_mode in ("fixed_auto", "full_auto"):
                    target_fov = float(plan.fov_at(t_pose))
                    if not math.isfinite(target_fov):
                        raise ValueError(f"plan fov is not finite: {target_fov!r}")
                    if self._smooth_fov is None:
                        self._smooth_fov = target_fov
                        self._smooth_fov_vel = 0.0
                    else:
                        (self._smooth_fov,
                         self._smooth_fov_vel) = critically_damped_step(
                            self._smooth_fov, self._smooth_fov_vel,
                            target_fov, real_dt, FOV_SMOOTH_TIME)
                    body["fieldOfView"] = round(self._smooth_fov, 3)
                if rig is not None and rig.mode == "fps":
                    target_offset = tuple(float(v) for v in plan.offset_at(t_pose))
                    if len(target_offset) != 3 or not all(
                            math.isfinite(v) for v in target_offset):
                        raise ValueError(f"plan offset is not finite xyz: {target_offset!r}")
                    smooth_time = (0.30 if plan.smart_composition
                                   else OFFSET_SMOOTH_TIME)
                    if self._smooth_offset is None:
                        self._smooth_offset = target_offset
                        self._smooth_offset_vel = (0.0, 0.0, 0.0)
                    else:
                        stepped = [critically_damped_step(
                            a, v, b, real_dt, smooth_time)
                            for a, v, b in zip(self._smooth_offset,
                                               self._smooth_offset_vel,
                                               target_offset)]
                        self._smooth_offset = tuple(v for v, _ in stepped)
                        self._smooth_offset_vel = tuple(
                            v for _, v in stepped)
                    x, y, z = self._smooth_offset
                    body["selectionOffset"] = {"x": x, "y": y, "z": z}
                    self.min_cam_height = y if self.min_cam_height is None else min(self.min_cam_height, y)
                    rot = plan.rotation_at(t_pose)
                    if rot is not None:
                        if not isinstance(rot, dict) or not all(
                                isinstance(v, (int, float))
                                and not isinstance(v, bool)
                                and math.isfinite(v) for v in rot.values()):
                            raise ValueError(f"plan rotation is not finite: {rot!r}")
                        if self._smooth_rot is None:
                            self._smooth_rot = {k: float(v) for k, v in rot.items()}
                            self._smooth_rot_vel = {
                                k: 0.0 for k in rot}
                        else:
                            for k, target in rot.items():
                                prev = self._smooth_rot.get(k, float(target))
                                delta = (float(target) - prev + 180.0) % 360.0 - 180.0
                                value, vel = critically_damped_step(
                                    prev,
                                    self._smooth_rot_vel.get(k, 0.0),
                                    prev + delta, real_dt,
                                    ROTATION_SMOOTH_TIME)
                                self._smooth_rot[k] = value
                                self._smooth_rot_vel[k] = vel
                        body["cameraRotation"] = dict(self._smooth_rot)

                # 60Hz API write cadence. This avoids saturating the local HTTPS Replay API.
                if plan.sel_name and now - self._last_heartbeat >= HEARTBEAT:
                    body.update(selectionName=plan.sel_name, cameraAttached=True,
                                cameraMode="fps" if (rig is not None and rig.mode == "fps") else "top")
                    self._last_heartbeat = now
                    self.heartbeats += 1

                if body and (now - self._last_api_send >= self._adaptive_api_dt):
                    # Replay API often takes >100ms per POST on real Windows
                    # systems. Avoid jumping straight across those missing
                    # poses; limit only when *observed* latency is high.
                    interval = now - self._last_render_at if self._last_render_at else 0.0
                    body = limit_camera_post(
                        body, self._last_render_body, interval,
                        slow_api=self._recent_render_ms >= 45.0)
                    if (getattr(plan, "_live_engine_target_lock", False) or plan.camera_control_mode in ("fixed_auto", "full_auto")) and "selectionOffset" in body:
                        # The last limiter/smoother may have moved the camera.
                        # Aim from the actual SENT offset, not from its future
                        # unsmoothed position. Offset smoothing keeps motion smooth.
                        position = body["selectionOffset"]
                        aimed = target_center_rotation(tuple(position[k] for k in ("x", "y", "z")))
                        if self._last_render_body and self._last_render_body.get("cameraRotation"):
                            previous_yaw = float(self._last_render_body["cameraRotation"]["x"])
                            aimed["x"] = previous_yaw + (aimed["x"] - previous_yaw + 180.0) % 360.0 - 180.0
                        body["cameraRotation"] = aimed
                        self._smooth_rot = dict(aimed)
                        self._smooth_rot_vel = {k: 0.0 for k in aimed}
                    if not self._is_current(generation, stop_event):
                        return
                    api_t0 = time.perf_counter()
                    self.api.set_render(**body)
                    if not self._is_current(generation, stop_event):
                        return
                    api_ms = (time.perf_counter() - api_t0) * 1000.0
                    self._record_diag(body, interval, api_ms,
                                      current_speed)
                    self._last_render_body = body
                    self._last_render_at = api_t0
                    self._recent_render_ms = (api_ms if self._recent_render_ms == 0.0
                                              else 0.35 * api_ms + 0.65 * self._recent_render_ms)
                    self.api_calls += 1
                    self.max_api_latency_ms = max(self.max_api_latency_ms, api_ms)
                    # Keep slow HTTP calls from monopolizing the
                    # animation loop, but measure the cadence from
                    # the send START: stamping completion made the
                    # real period latency + adaptive_dt (a 45ms API
                    # at a 58ms cadence sent only ~10 poses/s, and
                    # the held pose jumped at every write -- fix36).
                    desired = max(self.api_dt,
                                  min(0.120, api_ms * 0.00105))
                    self._adaptive_api_dt += (desired - self._adaptive_api_dt) * 0.35
                    if api_ms >= 25.0:
                        self.api_slow_calls += 1
                    self._last_api_send = api_t0

                # Protect Replay API from two alternating high-frequency
                # write streams (render + playback). Sudden speed changes
                # remain interpolated locally between bounded writes.
                # Playback speed uses the same serialized HTTPS channel.
                # Fewer tiny speed corrections leave more time for the actual
                # camera updates when Replay API replies take >50-100ms.
                # Large slow-motion transitions still take priority.
                if (self._sent_speed is None or
                        ((now - self._last_speed_send) >=
                         (0.13 if abs(current_speed - self._sent_speed) >= 0.12 else 0.28) and
                         abs(current_speed - self._sent_speed) > 0.035)):
                    if not self._is_current(generation, stop_event):
                        return
                    self.api.set_playback(speed=round(current_speed, 3))
                    if not self._is_current(generation, stop_event):
                        return
                    self._sent_speed = current_speed
                    self._last_speed_send = time.perf_counter()
                self.consecutive_errors = 0
            except Exception:
                # Every failure (API, plan math, type errors) keeps
                # the worker alive with exponential backoff instead
                # of killing the thread silently or retrying at
                # 144Hz.  stop_event.wait keeps stop() responsive.
                if not self._is_current(generation, stop_event):
                    return
                self.errors += 1
                self.consecutive_errors += 1
                backoff = min(
                    self._BACKOFF_CAP,
                    self._BACKOFF_BASE
                    * (2 ** min(self.consecutive_errors - 1, 10)))
                stop_event.wait(backoff)
                next_tick = time.perf_counter()
                last_now = next_tick
                continue
            next_tick += self.dt
            sleep_for = next_tick - time.perf_counter()
            if sleep_for > 0:
                stop_event.wait(sleep_for)
            elif sleep_for < -0.05:
                next_tick = time.perf_counter()


def _fallback_top(api: ReplayAPI, sel: str, base_fov: float, why: str) -> RigInfo:
    api.set_render(selectionName=sel, cameraMode="top", cameraAttached=True,
                   fieldOfView=base_fov, selectionOffset=ZERO)
    return RigInfo(mode="top", note=why, fell_back=True)


def attach_to_player(api: ReplayAPI, p: Player, style: str, dist_scale: float = 0.8,
                     base_fov: float = BASE_FOV, settle: float = 0.25,
                     log: Callable = lambda m: None,
                     third_elev: float = 28.0, third_dist: float = 950.0, height: float = 0.0,
                     safe_axes: bool = False) -> RigInfo:
    """固定プレイヤーをカメラ対象にして追従させる。

    三人称については、プレビュー/録画をまたいで成功したリグを再利用する。
    Replay API は seek 直後や地形・遮蔽物付近で cameraRotation の返却が一時的に
    不安定になることがあるため、毎回「軸を再推定して失敗したらFPSへ変更」しない。
    現在値で軸を取れない場合は、同じ対象の直近の成功キャリブレーションを使う。
    """
    sel = p.selection_name or p.champion
    # The old 'third_common' key let #6 BLUE normal third (calibrated
    # from a stale 7,800-unit top camera) poison #7/#9's rotation and
    # stabilization. Keep calibrated axes and last-good direction per
    # player *and* camera preset. Never reuse another mode's stale rig.
    cache_key = (sel, str(p.team).upper(), style)
    if safe_axes:
        cache_key = (*cache_key, "smart_v1")  # never seed legacy calibrated modes
    cached = _TPS_CALIBRATION.get(cache_key)
    repair_axes = safe_axes or live_framing_policy(p.team, style)["target_lock"]

    api.set_render(selectionName=sel, cameraMode="top", cameraAttached=True,
                   fieldOfView=base_fov, selectionOffset=ZERO)
    if style not in FPS_STYLES and style != "orbit":
        return RigInfo(mode="top", note="手動カメラ（上からの視点）で対象を追従")

    time.sleep(settle)
    r_top = api.render()
    C, rot = _vec(r_top.get("cameraPosition")), r_top.get("cameraRotation")
    def log_read(phase, payload, **extra):
        # Observe existing reads only; do not alter approved camera poses.
        log("CAMERA_QA_BASELINE " + json.dumps({
            "phase": phase, "style": style, "team": str(p.team),
            "requested_selection_name": sel,
            "observed_selection_name": payload.get("selectionName"),
            "observed_camera_mode": payload.get("cameraMode"),
            "camera_position": payload.get("cameraPosition"),
            "camera_rotation": payload.get("cameraRotation"),
            "selection_offset": payload.get("selectionOffset"), **extra,
        }, ensure_ascii=False, default=str))
    log_read("top_baseline", r_top)

    api.set_render(selectionName=sel, cameraMode="fps", cameraAttached=True, selectionOffset=ZERO)
    time.sleep(settle)
    r_fps = api.render()
    P = _vec(r_fps.get("cameraPosition"))
    log_read("attached_target_baseline", r_fps)

    if repair_axes:
        aliases = (p.aliases() if hasattr(p, "aliases") else
                   {norm(getattr(p, k, "")) for k in ("name", "riot_id", "summoner", "champion", "selection_name")})
        def coherent_pair(top, attached):
            c, point = _vec(top.get("cameraPosition")), _vec(attached.get("cameraPosition"))
            if c is None or point is None or not all(math.isfinite(v) for v in (*c, *point)):
                return False
            if top.get("cameraMode") != "top" or attached.get("cameraMode") != "fps":
                return False
            if top.get("cameraAttached") is not True or attached.get("cameraAttached") is not True:
                return False
            top_name, attached_name = top.get("selectionName"), attached.get("selectionName")
            # The API may return a summoner name for a champion-name request.
            # Compare the two observed selections, not two different aliases.
            if not top_name or not attached_name or norm(top_name) != norm(attached_name) or norm(top_name) not in aliases:
                return False
            for snapshot in (top, attached):
                offset = _vec(snapshot.get("selectionOffset"))
                if offset is None or not all(math.isfinite(v) for v in offset) or _len(offset) > 1.0:
                    return False
            delta = _sub(c, point)
            return 50.0 < math.hypot(delta[0], delta[2]) <= 4500.0 and delta[1] >= MIN_CLEARANCE

        # Re-read a matched top/attached pair while paused. Never infer the
        # orbit from another player's previous camera or reuse an old world P.
        for attempt in range(2):
            if coherent_pair(r_top, r_fps):
                break
            log("カメラ: 基準座標の対象/モード/距離が不一致。同じ対象のtop/fpsを再取得します")
            api.set_render(selectionName=sel, cameraMode="top", cameraAttached=True,
                           fieldOfView=base_fov, selectionOffset=ZERO)
            time.sleep(settle)
            r_top = api.render()
            log_read("reacquired_top_baseline", r_top, attempt=attempt+1)
            api.set_render(selectionName=sel, cameraMode="fps", cameraAttached=True, selectionOffset=ZERO)
            time.sleep(settle)
            r_fps = api.render()
            log_read("reacquired_attached_baseline", r_fps, attempt=attempt+1)
        if not coherent_pair(r_top, r_fps):
            info = _fallback_top(api, sel, base_fov, "同じ対象の基準座標を確認できず、安全な手動カメラ（上からの視点）へ切替")
            log("カメラ: " + info.note)
            return info
        C, P = _vec(r_top.get("cameraPosition")), _vec(r_fps.get("cameraPosition"))
        rot = r_top.get("cameraRotation")

    # 現在のAPI値が正常なら、それを優先してキャリブレーションする。
    current_v = _sub(C, P) if C is not None and P is not None else None
    current_h = None
    current_phi = None
    if current_v is not None:
        hl = math.hypot(current_v[0], current_v[2])
        if hl > 50:
            current_h = (current_v[0] / hl, current_v[2] / hl)
            current_phi = math.degrees(math.atan2(current_v[1], hl))

    axis = None
    sign = -1.0
    pitch_complement = False
    if isinstance(rot, dict) and current_phi is not None:
        axis, pitch_complement = _pitch_calibration(rot, current_phi)
        if axis:
            try:
                sign = 1.0 if float(rot[axis]) >= 0 else -1.0
            except Exception:
                axis = None
    if repair_axes:
        # The measured engine contract is X=yaw, Y=pitch, Z=roll on BOTH
        # teams. Comparing a stale offset's elevation to Euler values mistook
        # yaw X=0 for pitch and later sent side yaw through roll Z=-192.
        axis, sign, pitch_complement = "y", 1.0, False

    # Seek can return an old/unsettled render transform. One read-only retry
    # often returns the rotation after camera mode has actually updated.
    if style in THIRD_STYLES and not axis and current_phi is not None:
        try:
            candidate = api.render().get('cameraRotation')
            if isinstance(candidate, dict):
                retry_axis, retry_complement = _pitch_calibration(candidate, current_phi)
                if retry_axis:
                    axis, pitch_complement = retry_axis, retry_complement
                    rot = candidate
                    sign = 1.0 if float(candidate[axis]) >= 0 else -1.0
                    log('カメラ: 追加のReplay API確認で三人称回転軸を取得')
        except ReplayApiError:
            pass

    # ここが重要: 現在の cameraRotation だけで軸を決められなくても、
    # 過去に成功した三人称リグがあれば、それを録画時にも再利用する。
    if style in THIRD_STYLES and cached and not repair_axes:
        cached_axis = cached.get("axis", "")
        cached_sign = float(cached.get("sign", -1.0))
        if not axis and cached_axis:
            axis = cached_axis
            sign = cached_sign
            pitch_complement = bool(cached.get('pitch_complement', False))
            log(f"カメラ: 保存済み三人称リグを再利用 (軸 {axis}, 符号 {sign:+.0f})")
        elif axis:
            # 現在値が取れた場合でも、符号は成功済みキャリブレーションを優先。
            # seek直後に符号だけ反転するケースを避ける。
            if cached_axis == axis:
                sign = cached_sign
                pitch_complement = bool(cached.get('pitch_complement', False))

    # 座標が一時的に欠けた場合も、成功済みキャリブレーションの水平方向を使う。
    h = current_h
    if h is None and cached and cached.get("h"):
        h = tuple(cached["h"])
        log("カメラ: 保存済み三人称の水平方向を再利用")

    v = current_v
    if v is None and cached and cached.get("v"):
        v = tuple(cached["v"])
        log("カメラ: 保存済み三人称の基準オフセットを再利用")

    # P が取れない場合だけ、過去のPを使う。これは一時的なAPI欠落への保険。
    if P is None and cached and cached.get("P"):
        P = tuple(cached["P"])
        log("カメラ: 保存済み三人称の基準位置を再利用")

    # 通常の一人称（FPS）/自動カメラ・三人称の基準値が作れない場合は従来通り安全に手動カメラへ。
    if P is None or v is None or _len(v) < 300 or v[1] < MIN_CLEARANCE:
        info = _fallback_top(api, sel, base_fov, "カメラ位置が安定せず自動カメラ・三人称／一人称（FPS）を構成できないため手動カメラ（上からの視点）に切替")
        log("カメラ: " + info.note)
        return info

    # Some Replay API seeks return an *old top-camera coordinate* after
    # player FPS positioning has already advanced. QA #1/#6 measured 7–8k
    # horizontal game units, while good #2/#7 were about 1.8–2.6k. Never
    # use such a stale coordinate to establish the normal-third orbit axis.
    if style == "third" and current_v is not None:
        horizontal_distance = math.hypot(current_v[0], current_v[2])
        if horizontal_distance > 4500.0:
            if cached and cached.get("h"):
                h = tuple(cached["h"])
                log(f"カメラ: stale top-camera基準 {horizontal_distance:.0f} を破棄して前回の安定方位を再利用")
            else:
                # Empirical rear direction shared by QA's good RED #2 and BLUE #7.
                # This is a conservative fallback, not a map-location detector.
                h = (-0.52, -math.sqrt(1.0-0.52**2))
                log(f"カメラ: stale top-camera基準 {horizontal_distance:.0f} を破棄して安全後方方位で再計算")

    if h is None:
        hl = math.hypot(v[0], v[2])
        h = (v[0] / hl, v[2] / hl) if hl > 50 else (0.0, -1.0)

    # 三人称は「現在軸」または「保存軸」のどちらかがあれば維持する。
    third = style in THIRD_STYLES and bool(axis)
    if style in THIRD_STYLES and not third:
        log(f"カメラ診断: 三人称キャリブレーション未成立 / "
            f"仰角={current_phi!s} / 回転API={rot!s}。地形への埋まりを防ぐため安全な手動カメラ（上からの視点）へ切り替えます")
        return _fallback_top(api, sel, base_fov,
                             '自動カメラ・三人称の角度を取得できず、安全な手動カメラ（上からの視点）で対象を追従する形へ切替（実際のカメラは三人称ではありません）')
    note_extra = ""
    rot_use = dict(rot) if isinstance(rot, dict) else None

    if third:
        e = math.radians(third_elev)
        off = (
            h[0] * third_dist * math.cos(e),
            third_dist * math.sin(e),
            h[1] * third_dist * math.cos(e),
        )
        if rot_use is None:
            # 現在回転が欠けた場合は保存済み回転を使う。
            rot_use = dict(cached.get("rot", {})) if cached else {}
        if not rot_use:
            # 軸だけ分かって回転全体が取れないケースは、他軸を壊さないため
            # 最小限の回転を作る。Replay側が補正できるよう三人称を維持する。
            rot_use = {"x": 0.0, "y": 0.0, "z": 0.0}
        rot_use[axis] = sign * (90.0 - third_elev if pitch_complement else third_elev)
        forced_axes = style == "third" or (style == "geo_aim" and str(p.team).upper() in ("CHAOS", "RED"))
        if repair_axes:
            rot_use = target_center_rotation(off)
        elif forced_axes:
            # Keep the safe Y pitch convention consistent with the cached rig.
            axis, sign, pitch_complement = "y", 1.0, False
            rot_use = {"x": 0.0, "y": max(18.0, min(58.0, float(third_elev))), "z": 0.0}
        else:
            stable = _TPS_STABLE_ROTATIONS.get((*cache_key, axis)) or (cached.get('rot') if cached else None)
            rot_use = stabilize_non_pitch_rotation(rot_use, stable, axis, log=log)
    else:
        if style in THIRD_STYLES:
            note_extra = " (保存済み三人称リグもなく、方向を特定できないため一人称（FPS）風)"
        off = (v[0] * dist_scale, v[1] * dist_scale, v[2] * dist_scale)

    if safe_axes:
        # FPS/follow/Orbit also need a canonical provisional pose. Do not
        # briefly send a stale top-camera roll before the final pre-roll check.
        rot_use = target_center_rotation(off)
    api.set_render(cameraMode="fps", cameraAttached=True,
                   selectionOffset={"x": off[0], "y": off[1], "z": off[2]},
                   cameraRotation=rot_use, fieldOfView=base_fov)
    time.sleep(settle)
    validation_render = api.render()
    Q = _vec(validation_render.get("cameraPosition"))
    log_read("position_validation", validation_render, target_position=P,
             planned_selection_offset=off,
             expected_camera_position=tuple(P[i]+off[i] for i in range(3)))
    if Q is None:
        info = _fallback_top(api, sel, base_fov, "カメラ位置を検証できないため手動カメラ（上からの視点）に切替")
        log("カメラ: " + info.note)
        return info

    expected = (P[0] + off[0], P[1] + off[1], P[2] + off[2])
    err = _len(_sub(Q, expected))
    clearance = Q[1] - P[1]

    # 三人称では地形/遮蔽物によるReplay側の補正をある程度許容する。
    # 「少し位置がずれた」だけで一人称（FPS）/手動カメラへ切り替えない。
    if third:
        max_err = max(260.0, 0.42 * _len(off) + 90.0)
        min_clearance = max(120.0, MIN_CAM_HEIGHT * 0.55)
    else:
        max_err = 0.25 * _len(off) + 50
        min_clearance = MIN_CLEARANCE * 0.6

    if err > max_err or clearance < min_clearance or clearance < max(0.0, off[1] * 0.35):
        # 三人称なら、検証値が一時的に地形補正されただけの可能性が高い。
        # 保存済みリグがある場合は1回だけ同じ三人称設定を再送して再検証する。
        if third and cached:
            log(f"カメラ: 三人称の初回検証が不安定 (誤差{err:.0f}, 高さ{clearance:.0f})。同じリグを再送します")
            api.set_render(cameraMode="fps", cameraAttached=True,
                           selectionOffset={"x": off[0], "y": off[1], "z": off[2]},
                           cameraRotation=rot_use, fieldOfView=base_fov)
            time.sleep(max(0.15, settle * 0.6))
            Q2 = _vec(api.render().get("cameraPosition"))
            if Q2 is not None:
                Q, clearance = Q2, Q2[1] - P[1]
                err = _len(_sub(Q2, expected))
                if err <= max_err * 1.25 and clearance >= min_clearance:
                    note = f"自動カメラ・三人称 OK (地面からの高さ {clearance:.0f}) (保存済みリグ再利用)"
                    return _cache_success(cache_key, P, v, rot_use, h, axis, sign, log, note, pitch_complement)

        info = _fallback_top(api, sel, base_fov,
                             f"カメラが想定位置になりません(誤差{err:.0f}, 高さ{clearance:.0f})。手動カメラ（上からの視点）に切替")
        log("カメラ: " + info.note)
        return info

    kind = "自動カメラ・三人称" if third else "一人称（FPS）風"
    note = f"{kind}カメラ OK (地面からの高さ {clearance:.0f}){note_extra}"
    if third:
        return _cache_success(cache_key, P, v, rot_use, h, axis, sign, log, note, pitch_complement)
    return RigInfo(mode="fps", P=P, v=v, rot=rot_use, third=False,
                   pitch_axis="", pitch_sign=sign, h=h, note=note)


def _cache_success(cache_key, P, v, rot, h, axis, sign, log, note,
                   pitch_complement=False) -> RigInfo:
    """成功した三人称リグを次の seek/録画でも再利用できる形で保存する。"""
    if axis and isinstance(rot, dict):
        _TPS_STABLE_ROTATIONS[(*cache_key, axis)] = dict(rot)
    _TPS_CALIBRATION[cache_key] = {
        "P": tuple(P) if P is not None else None,
        "v": tuple(v) if v is not None else None,
        "h": tuple(h) if h is not None else (0.0, -1.0),
        "rot": dict(rot or {}),
        "axis": axis or "",
        "sign": float(sign),
        "pitch_complement": bool(pitch_complement),
    }
    log("カメラ: " + note)
    return RigInfo(mode="fps", P=P, v=v, rot=dict(rot or {}), third=True,
                   pitch_axis=axis or "", pitch_sign=float(sign), h=tuple(h),
                   pitch_complement=bool(pitch_complement), note=note)
