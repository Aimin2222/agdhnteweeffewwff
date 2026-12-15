"""League Director 方式のキーフレーム撮影（/replay/sequence）。

現方式は撮影中に 60Hz で HTTP POST し続けるため、遅延ジッタがそのまま
カメラの跳ねになる。本モジュールは代わりに、撮影前に 1 回だけ対象の
軌道をサンプリングし（パス1）、CameraPlan の相対オフセットを絶対座標の
キーフレーム列に変換して /replay/sequence へ 1 回 POST する（パス2）。
補間はゲーム側が行う。

sequence のカメラは絶対座標のみで対象追従できないため、対象位置は
事前サンプリングで絶対座標化する 2 パス方式を取る。

組み込み（live_capture.py への配線）は中央が行う。本モジュールは
部品だけを提供し、撮影本体（core/jobs.py、PC 側のみ）には触れない。
想定する組み込み手順:

1. ``sequence_enabled()`` が真なら、撮影前に ``sample_target_trajectory``
   で対象軌道を取り、``make_camera_plan`` + ``build_sequence_keyframes``
   でキーフレーム列を作る。ここではまだ POST しない（撮影本体の
   基準座標取得を sequence が壊すため。PC 2026-12-12）。
2. 撮影本体へは実 api の代わりに ``SequenceApiProxy(api, sequence)``
   を渡す。プロキシは再生中の最初の姿勢書込み（＝基準取得完了）の
   時点で、まず選択を外し（selectionName 空・cameraAttached=False・
   cameraMode="fps"）てから sequence をちょうど 1 回 POST し、以後は
   一時停止・再開を挟んでも解除も再 POST もせず、姿勢 set_render を
   落とし続ける（1842: top+選択が残って sequence と競合し、同じ時刻に
   単発ゴミフレームが出た）。HUD 等の書込みはそのまま通る。
3. 撮影終了後（成功・失敗とも）に ``clear_sequence`` で解除し、
   プロキシが保存した選択状態を復元する。どこかで例外が出たら
   中央が従来方式へフォールバックする。
"""
from __future__ import annotations

import bisect
import math
import os
import time

from core.camera import INTENSITY, CameraPlan, RigInfo
from .camera_solver import (
    ABSOLUTE_DISTANCE_FLOOR, CENTER_MARGIN_FRACTION,
    KILL_DISTANCE_FLOOR, PITCH_MAX_DEG, PITCH_MIN_DEG,
    REPLAYONLY_KILL_DISTANCE_FLOOR, camera_qa_gate,
    choose_occlusion_yaw_offset, framing_required_distance,
    occupancy_distance, subject_occupancy)

__all__ = [
    "SEQUENCE_UNVERIFIED_NOTE_JA",
    "CAMERA_CURVE_PRESETS",
    "DirectionalPlan",
    "SequenceApiProxy",
    "build_sequence_keyframes",
    "choose_camera_curve_preset",
    "clear_camera_selection",
    "clear_sequence",
    "restore_camera_selection",
    "keyframe_smoothness",
    "hermite_channel_values",
    "make_camera_plan",
    "post_sequence",
    "sample_target_trajectory",
    "sequence_enabled",
    "smooth_trajectory",
    "victim_focus_weight",
    "victim_max_focus_weight",
    "filter_trajectory_outliers",
    "framing_required_distance", "occupancy_distance",
    "subject_occupancy", "choose_occlusion_yaw_offset",
    "camera_qa_gate",
    "framing_required_distance",
    "FINALE_SMOOTH_SIGMA_SECONDS",
    "aa_windows_from_plan_shot",
    "ThrottledCameraProxy",
    "camera_send_decision",
    "camera_send_hz",
]

#: 実機未検証である旨の注記。ログや診断表示にそのまま使える。
SEQUENCE_UNVERIFIED_NOTE_JA = (
    "キーフレーム撮影（/replay/sequence）は実機未検証です。"
    "対象位置の推定（cameraPosition - selectionOffset）と、"
    "sequence 補間によるカメラ追従が実機で意図どおり動くかは未確認のため、"
    "失敗時は従来の 60Hz 書込み方式へフォールバックしてください。"
)

_ENV_VAR = "MONTAGE_SEQUENCE_CAMERA"
_DISABLED_VALUES = frozenset({"0", "false", "off"})

#: 再生中にプロキシが落とすカメラ姿勢キー（HUD 等は落とさない）。
POSE_RENDER_KEYS = frozenset({
    "selectionOffset",
    "cameraRotation",
    "cameraAttached",
    "cameraMode",
    "selectionName",
    "fieldOfView",
})


def sequence_enabled(env=None) -> bool:
    """キーフレーム撮影を使うか。既定 ON。

    環境変数 ``MONTAGE_SEQUENCE_CAMERA`` が "0" / "false" / "off"
    （大文字小文字・前後空白は無視）のときだけ無効。未設定・空・
    それ以外の値は有効。``env`` はテスト用のマッピング差し替え。
    """
    source = os.environ if env is None else env
    value = source.get(_ENV_VAR)
    if value is None:
        return True
    return str(value).strip().lower() not in _DISABLED_VALUES


def _finite_float(value, what: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} が数値ではありません: {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{what} が有限値ではありません: {value!r}")
    return number


def _finite_vec3(value, what: str) -> tuple:
    if isinstance(value, dict):
        try:
            items = (value["x"], value["y"], value["z"])
        except KeyError:
            raise ValueError(f"{what} に x/y/z がありません: {value!r}") from None
    else:
        try:
            items = tuple(value)
        except TypeError:
            raise ValueError(f"{what} が 3 成分ではありません: {value!r}") from None
        if len(items) != 3:
            raise ValueError(f"{what} が 3 成分ではありません: {value!r}")
    return tuple(_finite_float(v, f"{what} の成分") for v in items)


def _validate_samples(samples) -> list:
    """[(match_time, (x, y, z)), ...] を検証して float 化した列を返す。"""
    try:
        rows = list(samples)
    except TypeError:
        raise ValueError("samples が列ではありません") from None
    if len(rows) < 2:
        raise ValueError("samples は 2 点以上必要です")
    validated = []
    previous_t = None
    for index, row in enumerate(rows):
        try:
            raw_t, raw_xyz = row
        except (TypeError, ValueError):
            raise ValueError(
                f"samples[{index}] が (時刻, 座標) の組ではありません: {row!r}"
            ) from None
        t = _finite_float(raw_t, f"samples[{index}] の時刻")
        xyz = _finite_vec3(raw_xyz, f"samples[{index}] の座標")
        if previous_t is not None and t <= previous_t:
            raise ValueError(
                f"samples の時刻が単調増加ではありません: {previous_t} -> {t}")
        previous_t = t
        validated.append((t, xyz))
    return validated


#: 対象軌道の零位相平滑化の標準偏差（秒）。中心対称カーネルなので
#: 遅れは出ない。チャンプのクリック方向転換・サンプリング時刻の
#: ジッタ・render 値の量子化を、対象が画角中心から外れる量が
#: 数十ユニット（距離 ~950 に対して数 %）に収まる範囲で均す。
#: fix35 の三角 [1,2,3,2,1] 1 回（実効 sigma ~0.07 秒相当だが
#: サンプル間隔が不均一だと時間幅が伸縮した）から、等間隔格子上の
#: 時間基準ガウスに替えて強めた（fix36、PC診断: 加速度平均
#: 3.0〜4.1、反転率 21%）。
TARGET_SMOOTH_SIGMA_SECONDS = 0.25  # fix61 anti-flicker
#: fix38: finale trajectory smoothing is stronger (19:00
#: finale reversal/jump was the worst of every shot).
FINALE_SMOOTH_SIGMA_SECONDS = 0.35  # fix61
#: キーフレーム間隔の既定。0.1 秒だとゲーム側の線形補間で速度が
#: 0.1 秒ごとに段差になる。1/30 秒に密化し、滑らかな曲線上の点を
#: 渡すことで速度の段差を約 1/3 にする（fix36）。
# fix61: 60Hz keys.  30Hz linear keys made game-side
# interpolation velocity step every other captured frame
# (1620 flicker, velocity_change p95 420 u/s per key).
KEY_STEP_SECONDS = 1.0 / 60.0
_GRID_STEP_SECONDS = 0.02

#: fix41 camera curve presets.  Each preset is only a bundle
#: of interpolation/smoothing parameters plus a modest
#: distance/FOV shaping over the shot; the plan's framing
#: (style, arc, dolly, third_dist) is unchanged.
#:
#: * ``standard`` （標準）: exactly the pre-fix41 parameters.
#: * ``smooth`` （滑らか）: stronger zero-phase smoothing on
#:   every channel; for quiet scenes where any velocity step
#:   is visible because nothing else moves fast.
#: * ``push_in`` （寄り強め）: lighter FOV smoothing only.
#:   fix63 removed its distance/FOV push shaping (0.88x /
#:   1.25x): stacked push multipliers were a root cause of
#:   the too-close 1842 framing, so distance is now decided
#:   in exactly one place -- the solver occupancy band.
#: * ``linger`` （余韻長め）: finale-strength target smoothing
#:   so the last shot settles instead of still travelling.
#:
#: Presets carry smoothing only (fix63): no distance or FOV
#: shaping multipliers anywhere in the sequence path.
CAMERA_CURVE_PRESETS = {
    "standard": {
        "label_ja": "標準",
        "target_sigma": TARGET_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.04,
        "rotation_sigma": 0.05,
        "fov_sigma": 0.10,
    },
    "smooth": {
        "label_ja": "滑らか",
        "target_sigma": 0.15,
        "position_sigma": 0.07,
        "rotation_sigma": 0.08,
        "fov_sigma": 0.14,
    },
    "push_in": {
        "label_ja": "寄り強め",
        "target_sigma": TARGET_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.04,
        "rotation_sigma": 0.05,
        "fov_sigma": 0.06,
    },
    "linger": {
        "label_ja": "余韻長め",
        "target_sigma": FINALE_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.09,
        "rotation_sigma": 0.10,
        "fov_sigma": 0.18,
    },
}


def choose_camera_curve_preset(tier=None, finale=False,
                               multi_kill=False, energy=None,
                               kill_count=None) -> str:
    """Auto-judge the camera curve preset for one shot (fix41).

    Finale always lingers; a hot tier, a multi-kill, two or
    more kills, or high energy pushes in; a quiet tier (or
    very low energy) goes smooth; everything else is the
    standard curve.  Unknown tier/energy values fall back to
    standard rather than guessing."""
    if finale:
        return "linger"
    kills = kill_count
    if kills is not None:
        try:
            kills = int(kills)
        except (TypeError, ValueError):
            kills = None
    energy_value = None
    if energy is not None:
        try:
            energy_value = float(energy)
        except (TypeError, ValueError):
            energy_value = None
        if energy_value is not None \
                and not math.isfinite(energy_value):
            energy_value = None
    if tier == "hot" or multi_kill or (kills is not None
                                       and kills >= 2) \
            or (energy_value is not None and energy_value >= 0.75):
        return "push_in"
    if tier == "quiet" or (energy_value is not None
                           and energy_value <= 0.25):
        return "smooth"
    return "standard"


def _gaussian_weights(sigma: float, step: float) -> list:
    """Truncated (3 sigma) symmetric Gaussian kernel, normalised."""
    radius = max(1, int(math.ceil(3.0 * sigma / step)))
    weights = [math.exp(-0.5 * (i * step / sigma) ** 2)
               for i in range(-radius, radius + 1)]
    total = sum(weights)
    return [w / total for w in weights]


def _reflected_index(index: int, count: int) -> int:
    """Point-reflection index mapping (linear motion stays exact)."""
    if count == 1:
        return 0
    period = 2 * (count - 1)
    index %= period
    return index if index < count else period - index


def _smooth_grid(values: list, sigma: float, step: float) -> list:
    """Zero-phase Gaussian smoothing of vec3 rows on a uniform grid.

    Ends use point reflection through the end values, so constant
    and linear motion pass through unchanged (no end lag, no
    pull-in at the shot boundaries)."""
    if sigma <= 0 or len(values) < 3:
        return list(values)
    weights = _gaussian_weights(sigma, step)
    radius = len(weights) // 2
    n = len(values)
    if radius >= n:
        # Very short channel: shrink the kernel to fit the
        # point-reflection range instead of wrapping around.
        keep = 2 * (n - 1) + 1
        start = (len(weights) - keep) // 2
        weights = weights[start:start + keep]
        total = sum(weights)
        weights = [w / total for w in weights]
        radius = len(weights) // 2
    out = []
    for i in range(n):
        acc = [0.0, 0.0, 0.0]
        for k, weight in enumerate(weights):
            j = _reflected_index(i + k - radius, n)
            # Point reflection: value beyond an end is the end
            # value mirrored, not the wrapped sample itself.
            src = values[j]
            if i + k - radius < 0:
                src = tuple(2.0 * values[0][a] - src[a]
                            for a in range(3))
            elif i + k - radius >= n:
                src = tuple(2.0 * values[-1][a] - src[a]
                            for a in range(3))
            for axis in range(3):
                acc[axis] += weight * src[axis]
        out.append(tuple(acc))
    return out


class _TargetCurve:
    """Smoothed target trajectory evaluated as a C1 curve.

    Samples arrive at irregular poll times; smoothing them by
    index (fix35) makes the smoothing width in seconds stretch
    and shrink with API latency.  Instead the trajectory is
    resampled onto a uniform grid, Gaussian-smoothed zero-phase
    in time, and evaluated with Catmull-Rom interpolation, so
    keyframe positions lie on a curve with continuous velocity
    instead of a polyline whose velocity jumps at every sample.
    Outside the sampled range the end values are held (clamp),
    matching the previous behaviour."""

    def __init__(self, samples, sigma=TARGET_SMOOTH_SIGMA_SECONDS):
        rows = _validate_samples(samples)
        self._rows = rows
        self._t0 = rows[0][0]
        self._t1 = rows[-1][0]
        self._grid = None
        if len(rows) < 3 or sigma <= 0:
            return
        span = self._t1 - self._t0
        count = max(3, int(math.ceil(span / _GRID_STEP_SECONDS)) + 1)
        step = span / (count - 1)
        times = [row[0] for row in rows]
        grid = [_target_at(rows, times, self._t0 + i * step)
                for i in range(count)]
        self._grid = _smooth_grid(grid, sigma, step)
        self._step = step

    def at(self, t: float) -> tuple:
        if self._grid is None:
            times = [row[0] for row in self._rows]
            return _target_at(self._rows, times, t)
        if t <= self._t0:
            return self._grid[0]
        if t >= self._t1:
            return self._grid[-1]
        pos = (t - self._t0) / self._step
        index = int(math.floor(pos))
        u = pos - index
        grid = self._grid
        n = len(grid)

        def point(i):
            if i < 0:
                return tuple(2.0 * grid[0][a] - grid[-i][a]
                             for a in range(3))
            if i >= n:
                return tuple(2.0 * grid[-1][a] - grid[2 * (n - 1) - i][a]
                             for a in range(3))
            return grid[i]

        p0, p1, p2, p3 = (point(index - 1), point(index),
                          point(index + 1), point(index + 2))
        out = []
        for axis in range(3):
            # Catmull-Rom: tangents are centred differences, so
            # velocity is continuous across grid points.
            m1 = 0.5 * (p2[axis] - p0[axis])
            m2 = 0.5 * (p3[axis] - p1[axis])
            u2, u3 = u * u, u * u * u
            out.append((2 * u3 - 3 * u2 + 1) * p1[axis]
                       + (u3 - 2 * u2 + u) * m1
                       + (-2 * u3 + 3 * u2) * p2[axis]
                       + (u3 - u2) * m2)
        return tuple(out)


def smooth_trajectory(samples, radius=2) -> list:
    """対象軌道の零位相平滑化（fix36 で強化）。

    サンプリングはポーリング時刻のジッタと render 値の量子化を
    そのまま含み、チャンプ自体もクリックごとに方向を変えるため、
    生の軌道を絶対座標キーにするとカメラ速度がサンプルごとに
    跳ねる。等間隔格子へ再標本化し、時間基準のガウス
    （sigma = 0.055 * radius 秒、既定 0.11 秒）で中心対称に
    平滑化して元の時刻で評価する。中心対称なので遅れは出ず、
    等速直線運動は端点含め不変。急なダッシュは角が丸くなるが、
    カメラが対象から外れる量はその丸みの範囲（数十ユニット）に
    収まる。"""
    rows = _validate_samples(samples)
    if radius < 1 or len(rows) < 3:
        return rows
    curve = _TargetCurve(rows, sigma=0.055 * float(radius))
    return [(t, curve.at(t)) for t, _xyz in rows]


def _target_at(samples: list, times: list, t: float) -> tuple:
    """サンプル間を線形補間した対象位置。範囲外は端でクランプ。"""
    if t <= times[0]:
        return samples[0][1]
    if t >= times[-1]:
        return samples[-1][1]
    index = bisect.bisect_right(times, t)
    t0, xyz0 = samples[index - 1]
    t1, xyz1 = samples[index]
    ratio = (t - t0) / (t1 - t0)
    return tuple(a + (b - a) * ratio for a, b in zip(xyz0, xyz1))


def _smooth_key_channel(values: list, times: list,
                        sigma: float) -> list:
    """Zero-phase Gaussian smoothing of a keyframe channel.

    ``values`` are vec3 rows at (near-)uniform ``times``.  Used
    for the final position/rotation/FOV keys so analytic plan
    kinks (cue windows, scene-keyframe joins) do not reach the
    game as velocity steps.  Point-reflected ends keep constant
    and linear channels unchanged."""
    if sigma <= 0 or len(values) < 3:
        return list(values)
    step = (times[-1] - times[0]) / (len(times) - 1)
    if step <= 0:
        return list(values)
    return _smooth_grid(values, sigma, step)


def _unwrap_degrees(values: list) -> list:
    """Remove +-360 jumps from an angle series (yaw wrap)."""
    out = []
    offset = 0.0
    previous = None
    for value in values:
        if previous is not None:
            delta = (value - previous + 180.0) % 360.0 - 180.0
            offset += delta - (value - previous)
        out.append(value + offset)
        previous = value
    return out


def keyframe_smoothness(sequence) -> dict:
    """Velocity/acceleration stats of the position keyframes.

    Recorded in the diagnostics JSON so the next PC run shows
    whether the keys themselves are smooth before blaming the
    game-side interpolation or the presentation effects.
    Acceleration is the per-key velocity change (world units/s
    per key interval); direction reversals count consecutive
    key steps pointing opposite ways while actually moving."""
    keys = (sequence or {}).get("cameraPosition") or []
    points = []
    for key in keys:
        try:
            value = key["value"]
            points.append((float(key["time"]),
                           (float(value["x"]), float(value["y"]),
                            float(value["z"]))))
        except (KeyError, TypeError, ValueError):
            continue
    if len(points) < 3:
        return {"position_keyframes": len(points)}
    velocities = []
    for (t0, a), (t1, b) in zip(points, points[1:]):
        dt = max(1e-9, t1 - t0)
        velocities.append(tuple((b[i] - a[i]) / dt for i in range(3)))
    speeds = [math.sqrt(sum(v * v for v in vel))
              for vel in velocities]
    accel = [math.sqrt(sum((b[i] - a[i]) ** 2 for i in range(3)))
             for a, b in zip(velocities, velocities[1:])]
    reversals = 0
    moving = 0
    for a, b in zip(velocities, velocities[1:]):
        if math.sqrt(sum(v * v for v in a)) > 60.0 and \
                math.sqrt(sum(v * v for v in b)) > 60.0:
            moving += 1
            if sum(x * y for x, y in zip(a, b)) < 0:
                reversals += 1
    accel_sorted = sorted(accel)
    return {
        "position_keyframes": len(points),
        "key_step_seconds": round(
            (points[-1][0] - points[0][0]) / (len(points) - 1), 4),
        "camera_speed_mean": round(sum(speeds) / len(speeds), 1),
        "camera_speed_max": round(max(speeds), 1),
        "velocity_change_mean": round(sum(accel) / len(accel), 1),
        "velocity_change_p95": round(
            accel_sorted[min(len(accel) - 1,
                             int(0.95 * len(accel)))], 1),
        "velocity_change_max": round(max(accel), 1),
        "direction_reversals": reversals,
        "reversal_ratio": round(reversals / moving, 4) if moving else 0.0,
    }


# fix48 victim framing: around a kill the look-at point eases from
# the target to the killer/victim midpoint and the camera pulls
# back with their separation, so the person who dies stays in
# frame (1610 harsh review: close target-only framing pushed the
# victim to the edge/corner/behind terrain).
VICTIM_FOCUS_RAMP_IN = (-1.6, -0.4)   # seconds rel. kill
VICTIM_FOCUS_HOLD_END = 0.8
VICTIM_FOCUS_RAMP_OUT_END = 2.0
# fix59 A4: look-at victim weight is separation-linked.  Close
# victims keep the fix58 0.65 hero / 0.35 victim split (subject
# stays centred); a far victim (>=900 units) eases to the 0.5
# midpoint so the dying champion is not pushed out of frame
# (1055: kill picture missing / victim at the edge).  Smoothstep
# interpolation between the two separations, so the focus point
# never steps as the separation crosses a threshold.
VICTIM_FOCUS_WEIGHT_NEAR = 0.35
VICTIM_FOCUS_WEIGHT_FAR = 0.5
VICTIM_FOCUS_SEPARATION_NEAR = 400.0
VICTIM_FOCUS_SEPARATION_FAR = 900.0
# Back-compat name: the weight when separation is unknown/close.
VICTIM_MAX_FOCUS_WEIGHT = VICTIM_FOCUS_WEIGHT_NEAR
# Foreground occlusion (1610: trees/grass ate 30-50% of frame at
# low elevation; 1055: camera buried in tree/wall, subject lost):
# normal/replay-only takes never go below this.
MIN_ELEVATION_DEG = 40.0
# fix63 FOV band 55-60 (1842 reviews).  The old 45deg narrow
# FOV forced distance down for the same occupancy and was a
# direct cause of the too-close framing.  Plan FOV is clamped
# into this band in build_sequence_keyframes; no bonus, no
# offset rescaling -- the solver sees the real FOV.
SEQUENCE_FOV_MIN_DEG = 55.0
SEQUENCE_FOV_MAX_DEG = 60.0
# Back-compat name for importers; now the band floor.
NARROW_FOV_DEG = SEQUENCE_FOV_MIN_DEG
SEQUENCE_FOV_BONUS = 0.0


def _ease01(u):
    u = max(0.0, min(1.0, u))
    return u * u * (3.0 - 2.0 * u)


def victim_max_focus_weight(separation=None):
    """Full victim look-at weight for a separation (fix59 A4).

    0.35 at <=400 units, 0.5 at >=900, smoothstep in between.
    Unknown separation keeps the close/hero-centred 0.35."""
    if separation is None:
        return VICTIM_FOCUS_WEIGHT_NEAR
    try:
        sep = float(separation)
    except (TypeError, ValueError):
        return VICTIM_FOCUS_WEIGHT_NEAR
    if not math.isfinite(sep):
        return VICTIM_FOCUS_WEIGHT_NEAR
    u = ((sep - VICTIM_FOCUS_SEPARATION_NEAR)
         / (VICTIM_FOCUS_SEPARATION_FAR
            - VICTIM_FOCUS_SEPARATION_NEAR))
    return (VICTIM_FOCUS_WEIGHT_NEAR
            + (VICTIM_FOCUS_WEIGHT_FAR
               - VICTIM_FOCUS_WEIGHT_NEAR) * _ease01(u))


def victim_focus_weight(t, kill_time, separation=None):
    """0 away from the kill, separation-linked weight across it."""
    rel = float(t) - float(kill_time)
    a, b = VICTIM_FOCUS_RAMP_IN
    if rel <= a or rel >= VICTIM_FOCUS_RAMP_OUT_END:
        return 0.0
    peak = victim_max_focus_weight(separation)
    if rel < b:
        return peak * _ease01((rel - a) / (b - a))
    if rel <= VICTIM_FOCUS_HOLD_END:
        return peak
    return peak * (
        1.0 - _ease01((rel - VICTIM_FOCUS_HOLD_END)
                      / (VICTIM_FOCUS_RAMP_OUT_END
                         - VICTIM_FOCUS_HOLD_END)))


def victim_framing_stats(samples, victim_tracks):
    """Separation at each kill for diagnostics/log (pure)."""
    if not victim_tracks:
        return {"victim_tracks": 0}
    target = _TargetCurve(samples)
    rows = []
    for kill_time, track in victim_tracks:
        victim = _TargetCurve(track)
        a, b = target.at(kill_time), victim.at(kill_time)
        sep = math.sqrt(sum((a[i] - b[i]) ** 2 for i in range(3)))
        rows.append({
            "kill_time": round(float(kill_time), 3),
            "separation": round(sep, 1),
            "focus_weight": round(victim_max_focus_weight(sep), 3),
            "distance_factor": 1.0,
        })
    return {"victim_tracks": len(rows), "kills": rows}



def filter_trajectory_outliers(samples, spike_distance=500.0):
    """Remove single-sample position spikes from a trajectory.

    A sample farther than ``spike_distance`` from both
    neighbours while the neighbours are close to each other
    is a render/API glitch, not movement (a real dash/flash
    stays at the new position, so the next sample agrees
    with it and the point is kept).  Spikes are replaced by
    the neighbour midpoint.  Input is [(time, xyz), ...];
    returns a new list of the same shape."""
    rows = [(t, tuple(xyz)) for t, xyz in samples]
    if len(rows) < 3:
        return rows
    out = list(rows)
    for i in range(1, len(rows) - 1):
        prev_xyz = out[i - 1][1]  # already-cleaned neighbour
        xyz = rows[i][1]
        next_xyz = rows[i + 1][1]
        d_prev = math.sqrt(sum(
            (xyz[a] - prev_xyz[a]) ** 2 for a in range(3)))
        d_next = math.sqrt(sum(
            (xyz[a] - next_xyz[a]) ** 2 for a in range(3)))
        d_span = math.sqrt(sum(
            (next_xyz[a] - prev_xyz[a]) ** 2 for a in range(3)))
        if min(d_prev, d_next) > spike_distance \
                and d_span < 0.35 * min(d_prev, d_next):
            out[i] = (rows[i][0], tuple(
                0.5 * (prev_xyz[a] + next_xyz[a])
                for a in range(3)))
    return out


# fix63 quasi-dense linear keys.  fix62's sparse keys (gaps
# up to 0.75s) with smoothStep blend were rejected by all
# three 1842 reviews: smoothStep eases velocity to zero at
# every key, which fights enforceFrameRate frame boundaries
# (velocity steps at key times), and 0.75s gaps cannot track
# a moving subject.  Instead the dense internal solve is
# decimated to a regular 0.15s grid (inside the 0.1-0.25s
# band Gemini/Qwen converged on) plus exact kill anchors,
# and every channel blends "linear": game-side interpolation
# then reproduces the solved curve with small, uniform
# velocity steps instead of ease-in/ease-out pulses.
KEY_INTERVAL_TARGET_SECONDS = 0.15
KEY_INTERVAL_MIN_SECONDS = 0.10
KEY_INTERVAL_MAX_SECONDS = 0.25
KEY_BLEND = "linear"

# fix74 (DeepSeek x Qwen): internal Hermite, quasi-dense linear
# keys out.  Qwen's objections stand: a fixed-60Hz HTTP sender
# turns transport jitter into camera jitter, and sparse
# smoothStep keys ease velocity to zero at every key.  So the
# sequence is still posted ONCE with ~0.15s "linear" keys, but
# the VALUES on that grid now come from a C1 Hermite curve
# through sparser control points of the dense internal solve
# (ends + kill anchors mandatory, exact at control points),
# blended toward the raw solved value and deviation-capped so
# solver framing/occupancy cannot drift.  Hermite tangents are
# centred differences scaled by tension (0=linear-ish,
# 0.5=Catmull-Rom); 0.35 is the conservative DeepSeek value.
HERMITE_TENSION = 0.35
HERMITE_CONTROL_INTERVAL_SECONDS = 0.45
HERMITE_BLEND = 0.65
HERMITE_MAX_POSITION_DEVIATION = 60.0  # world units
HERMITE_MAX_ROTATION_DEVIATION_DEG = 2.0
HERMITE_MAX_FOV_DEVIATION_DEG = 1.0


def hermite_channel_values(times, values, eval_times,
                           tension=HERMITE_TENSION):
    """Cubic Hermite (C1) evaluation of one scalar channel.

    ``times``/``values`` are control points (strictly
    increasing times); returns one value per ``eval_times``,
    exact at control points and clamped outside the range.
    Tangents are centred differences x tension, one-sided at
    the ends.  Pure; invalid input raises ValueError."""
    times = [float(t) for t in times]
    values = [float(v) for v in values]
    if len(times) != len(values) or not times:
        raise ValueError("hermite: times/values length mismatch")
    if any(not math.isfinite(x) for x in times + values):
        raise ValueError("hermite: non-finite input")
    if any(b <= a for a, b in zip(times, times[1:])):
        raise ValueError("hermite: times must strictly increase")
    tension = float(tension)
    if not math.isfinite(tension) or not 0.0 <= tension <= 1.0:
        raise ValueError("hermite: tension out of range")
    n = len(times)
    if n == 1:
        return [values[0]] * len(eval_times)
    tangents = []
    for i in range(n):
        if i == 0:
            slope = (values[1] - values[0]) / (times[1] - times[0])
        elif i == n - 1:
            slope = ((values[-1] - values[-2])
                     / (times[-1] - times[-2]))
        else:
            slope = ((values[i + 1] - values[i - 1])
                     / (times[i + 1] - times[i - 1]))
        tangents.append(slope * tension * 2.0)
    out = []
    for t in eval_times:
        t = float(t)
        if t <= times[0]:
            out.append(values[0])
            continue
        if t >= times[-1]:
            out.append(values[-1])
            continue
        i = bisect.bisect_right(times, t) - 1
        span = times[i + 1] - times[i]
        u = (t - times[i]) / span
        u2, u3 = u * u, u * u * u
        out.append(
            (2 * u3 - 3 * u2 + 1) * values[i]
            + (u3 - 2 * u2 + u) * span * tangents[i] / 2.0
            + (-2 * u3 + 3 * u2) * values[i + 1]
            + (u3 - u2) * span * tangents[i + 1] / 2.0)
    return out


def _hermite_control_indices(key_times, kill_times=None):
    """Control-point indices: ends + kill anchors + ~0.45s grid."""
    n = len(key_times)
    if n <= 3:
        return list(range(n))
    keep = {0, n - 1}
    for kt in kill_times or ():
        keep.add(min(range(n), key=lambda i: abs(key_times[i] - kt)))
    t = key_times[0] + HERMITE_CONTROL_INTERVAL_SECONDS
    while t < key_times[-1]:
        keep.add(min(range(n), key=lambda i: abs(key_times[i] - t)))
        t += HERMITE_CONTROL_INTERVAL_SECONDS
    return sorted(keep)


def _hermite_blend_channel(key_times, dense_values, key_idx,
                           control_idx, max_deviation):
    """Hermite values on the quasi grid, blended + capped.

    Returns (values aligned with key_idx, max |deviation| from
    the raw solved value after blending/capping)."""
    control_times = [key_times[i] for i in control_idx]
    control_values = [dense_values[i] for i in control_idx]
    eval_times = [key_times[i] for i in key_idx]
    hermite = hermite_channel_values(
        control_times, control_values, eval_times)
    out, worst = [], 0.0
    for raw_i, h in zip(key_idx, hermite):
        raw = dense_values[raw_i]
        value = raw + HERMITE_BLEND * (h - raw)
        deviation = value - raw
        if abs(deviation) > max_deviation:
            value = raw + math.copysign(max_deviation, deviation)
            deviation = value - raw
        worst = max(worst, abs(deviation))
        out.append(value)
    return out, worst


def _quasi_dense_key_indices(key_times, kill_times=None):
    """Indices on a ~0.15s grid plus kill anchors.

    First/last and the nearest key to each kill are mandatory.
    Non-mandatory keys that would make a gap under 0.10s are
    dropped; gaps over 0.25s are split with dense midpoints.
    Returns (indices, interval stats dict)."""
    n = len(key_times)
    if n <= 3:
        return list(range(n)), {"min": None, "mean": None,
                                "max": None}
    mandatory = {0, n - 1}
    for kt in kill_times or ():
        mandatory.add(min(range(n),
                          key=lambda i: abs(key_times[i] - kt)))
    keep = set(mandatory)
    t = key_times[0] + KEY_INTERVAL_TARGET_SECONDS
    while t < key_times[-1]:
        keep.add(min(range(n), key=lambda i: abs(key_times[i] - t)))
        t += KEY_INTERVAL_TARGET_SECONDS
    indices = sorted(keep)
    # Split over-long gaps with dense midpoints.
    capped = [indices[0]]
    for idx in indices[1:]:
        while (key_times[idx] - key_times[capped[-1]]
               > KEY_INTERVAL_MAX_SECONDS
               and idx - capped[-1] > 1):
            mid = min(range(capped[-1] + 1, idx),
                      key=lambda i: abs(
                          key_times[i] - (key_times[capped[-1]]
                                          + KEY_INTERVAL_TARGET_SECONDS)))
            if mid <= capped[-1]:
                break
            capped.append(mid)
        capped.append(idx)
    # Drop non-mandatory keys too close to a mandatory anchor
    # (e.g. grid key 0.05s before the exact kill key).
    capped = [idx for idx in capped
              if idx in mandatory or all(
                  abs(key_times[idx] - key_times[m])
                  >= KEY_INTERVAL_MIN_SECONDS
                  for m in mandatory)]
    # Drop non-mandatory keys violating the minimum gap.
    pruned = [capped[0]]
    for idx in capped[1:]:
        if (idx not in mandatory
                and key_times[idx] - key_times[pruned[-1]]
                < KEY_INTERVAL_MIN_SECONDS):
            continue
        pruned.append(idx)
    if pruned[-1] != n - 1:
        pruned.append(n - 1)
    gaps = [key_times[b] - key_times[a]
            for a, b in zip(pruned, pruned[1:])]
    stats = ({"min": round(min(gaps), 4),
              "mean": round(sum(gaps) / len(gaps), 4),
              "max": round(max(gaps), 4)} if gaps else
             {"min": None, "mean": None, "max": None})
    return pruned, stats


def aa_windows_from_plan_shot(shot):
    """AA windows (match clock) from a planner shot dict.

    fix64 integration helper for the filming side
    (live_capture): pass the result as ``aa_windows=`` to
    build_sequence_keyframes.  Reads shot["aa_windows"]
    (every kill) and falls back to shot["aa_window"] (anchor
    kill); shots from older plans simply yield []."""
    if not isinstance(shot, dict):
        return []
    windows = shot.get("aa_windows")
    if isinstance(windows, (list, tuple)) and windows:
        return [dict(w) for w in windows if isinstance(w, dict)]
    window = shot.get("aa_window")
    if isinstance(window, dict) and window:
        return [dict(window)]
    camera = shot.get("camera")
    if isinstance(camera, dict):
        windows = camera.get("aa_windows")
        if isinstance(windows, (list, tuple)) and windows:
            return [dict(w) for w in windows
                    if isinstance(w, dict)]
    return []


def build_sequence_keyframes(samples, plan, start, end,
                             step=KEY_STEP_SECONDS,
                             smooth_sigma=None,
                             preset=None,
                             victim_tracks=None,
                             min_elevation_deg=None,
                             kill_times=None,
                             diagnostics=None,
                             kill_distance_floor=KILL_DISTANCE_FLOOR,
                             aa_windows=None
                             ) -> dict:
    """Build quasi-dense linear sequence keys (fix63).

    Desired offsets come from the plan at unit scale (no
    dist_scale / preset push multipliers -- distance is
    decided once, by the solver occupancy band + framing +
    floors).  Plan FOV is clamped to 55-60deg.  The dense
    internal solve is decimated to ~0.15s linear keys plus
    kill anchors.  QA gate failure triggers re-solves with
    safer params; the better result is kept and violations
    are recorded, never silently passed.  Diagnostics carry
    effective distance / occupancy min-mean-max (overall,
    normal, kill) so the pull-back is provable from the log.
    fix64: ``aa_windows`` (planner aa_window records on the
    match clock, e.g. aa_windows_from_plan_shot(shot)) push
    the camera in only during AA rushes; None is the fix63
    solve unchanged."""
    from .camera_solver import camera_qa_gate, solve_camera
    start = _finite_float(start, "start")
    end = _finite_float(end, "end")
    step = _finite_float(step, "step")
    if end <= start:
        raise ValueError(f"end は start より後である必要があります: {start}..{end}")
    if step <= 0:
        raise ValueError(f"step は正の値である必要があります: {step}")
    preset_name = "standard" if preset is None else preset
    if preset_name not in CAMERA_CURVE_PRESETS:
        raise ValueError(
            f"カメラ曲線プリセットが不正です: {preset!r}"
            f"（{sorted(CAMERA_CURVE_PRESETS)} のどれか）")
    curve_preset = CAMERA_CURVE_PRESETS[preset_name]
    sigma = (curve_preset["target_sigma"] if smooth_sigma is None
             else smooth_sigma)
    curve = _TargetCurve(samples, sigma=sigma)
    victim_curves = [(_finite_float(kt, "kill_time"),
                      _TargetCurve(track, sigma=sigma))
                     for kt, track in (victim_tracks or ())]
    count = int(math.floor((end - start) / step + 1e-9))
    key_times = [start + i * step for i in range(count + 1)]
    if end - key_times[-1] > 1e-9:
        key_times.append(end)
    else:
        key_times[-1] = end
    targets, focus_points, offsets, fovs = [], [], [], []
    framing_points, framing_scales, victim_points = [], [], []
    for t in key_times:
        target = curve.at(t)
        offset = _finite_vec3(plan.offset_at(t), f"offset_at({t})")
        fov = min(SEQUENCE_FOV_MAX_DEG, max(
            SEQUENCE_FOV_MIN_DEG,
            _finite_float(plan.fov_at(t), f"fov_at({t})")))
        focus = target
        points = [target]
        scales = [1.0]
        victim_point = None
        for kill_time, victim_curve in victim_curves:
            victim = victim_curve.at(t)
            separation = math.sqrt(sum(
                (target[a] - victim[a]) ** 2 for a in range(3)))
            weight = victim_focus_weight(t, kill_time, separation)
            if weight <= 0:
                continue
            focus = tuple(focus[a] + weight * (victim[a] - target[a])
                          for a in range(3))
            points.append(victim)
            # fix85: fade the victim's framing requirement in
            # with the normalised ramp shape (weight / peak,
            # smoothstep 0->1 across kill-1.6..-0.4, back to 0
            # by kill+2.0).  Joining the framing set at full
            # strength in one key jumped the hard distance
            # floor and produced the shot-001 hard
            # velocity_change spike no sigma re-solve could calm.
            peak = victim_max_focus_weight(separation)
            scales.append(min(1.0, weight / peak) if peak > 0
                          else 1.0)
            victim_point = victim
        targets.append(target)
        focus_points.append(focus)
        offsets.append(offset)
        fovs.append(fov)
        framing_points.append(points)
        framing_scales.append(scales)
        victim_points.append(victim_point)
    # FOV: gentle zero-phase smoothing, then re-clamp to the
    # 55-60 band (smoothing must not leave the band).
    fov_rows = _smooth_key_channel(
        [(v, 0.0, 0.0) for v in fovs], key_times,
        curve_preset["fov_sigma"])
    fovs = [min(SEQUENCE_FOV_MAX_DEG,
                max(SEQUENCE_FOV_MIN_DEG, row[0]))
            for row in fov_rows]

    def attempt(pitch_bonus, yaw_offset, sigma_scale=1.0):
        return solve_camera(
            key_times, targets, focus_points, offsets, fovs,
            kill_times=kill_times,
            min_pitch_deg=min_elevation_deg,
            kill_distance_floor=kill_distance_floor,
            framing_points=framing_points,
            framing_scales=framing_scales,
            victim_points=victim_points,
            pitch_bonus_deg=pitch_bonus,
            yaw_offset_deg=yaw_offset,
            smooth_sigma=max(0.20, curve_preset["position_sigma"])
            * sigma_scale,
            aa_windows=aa_windows)

    solved_offsets, rotations, rows, solver_diag = attempt(0.0, None)
    gate = camera_qa_gate(rows)
    attempts = 1
    if not gate["passed"]:
        # fix61: re-solve up to twice more with safer params
        # (higher pitch, planned yaw) and keep the best;
        # never film a known-bad solve when a better exists,
        # but never crash the whole production either.
        base_yaw = solver_diag["occlusion_yaw_offset_deg"]
        alt_yaw = base_yaw + 22.5 if base_yaw <= 0 else base_yaw - 22.5
        # fix73 (Qwen): gentler camera first -- wider smoothing
        # sigma calms velocity_change at the source; then the
        # fix61 pitch/yaw retries.  Keep the best by
        # (hard violations, total violations).
        # fix84: one extra, much gentler re-solve (sigma x4.5)
        # before giving up -- shot-004 on 2026-12-15 still had
        # hard velocity_change x2 after the x2.8 attempt.
        for pitch_bonus, yaw_off, sigma_scale in (
                (0.0, None, 1.8), (0.0, None, 2.8),
                (0.0, None, 4.5),
                (8.0, alt_yaw, 1.8), (12.0, 0.0, 2.8)):
            if gate["passed"]:
                break
            try:
                o2, r2, rows2, diag2 = attempt(
                    pitch_bonus, yaw_off, sigma_scale)
                gate2 = camera_qa_gate(rows2)
                attempts += 1
                if (gate2.get("hard_violation_count", 0),
                        gate2["violation_count"]) < (
                        gate.get("hard_violation_count", 0),
                        gate["violation_count"]):
                    solved_offsets, rotations, rows = o2, r2, rows2
                    solver_diag, gate = diag2, gate2
                    solver_diag["qa_resolve_kept"] = True
                    solver_diag["qa_resolve_sigma_scale"] = sigma_scale
            except Exception:
                pass
    positions_xyz = [
        tuple(focus_points[i][a] + solved_offsets[i][a]
              for a in range(3)) for i in range(len(key_times))]
    # fix63: no segment-start anchor delay.  It existed to
    # stop smoothStep easing in from a previous pose; with
    # linear keys posted once at shot start (selection
    # cleared) the first key is direct, and the one-key delay
    # only shifted kill alignment by a frame.
    if diagnostics is not None:
        diagnostics.update(solver_diag)
        diagnostics.update({
            "qa_gate": {k: gate.get(k) for k in (
                "passed", "degraded", "hard_violation_count",
                "soft_violation_count", "violation_count",
                "violations", "keys_checked", "dark_ratio")},
            "qa_gate_csv": gate["csv"],
            "qa_attempts": attempts,
            "qa_failed": not gate["passed"],
            # fix73: soft-only = degraded (keep, gentler
            # presentation); hard = still a filming failure.
            "qa_degraded": bool(gate.get("degraded")),
            "qa_hard_failed": bool(
                gate.get("hard_violation_count")),
            "effective_distance_start": rows[0]["distance"],
            "effective_distance_min":
                solver_diag["effective_distance"]["min"],
            "effective_distance_mean":
                solver_diag["effective_distance"]["mean"],
            "effective_distance_max":
                solver_diag["effective_distance"]["max"],
            "effective_occupancy_min":
                solver_diag["effective_occupancy"]["min"],
            "effective_occupancy_mean":
                solver_diag["effective_occupancy"]["mean"],
            "effective_occupancy_max":
                solver_diag["effective_occupancy"]["max"],
            "fov_deg": {"min": round(min(fovs), 2),
                        "mean": round(sum(fovs) / len(fovs), 2),
                        "max": round(max(fovs), 2)},
            "subject_occupancy_estimate": rows[len(rows) // 2]["occupancy"],
            "first_key_direct_set": True,
            "first_key_pitch_deg": rows[0]["pitch_deg"],
            "first_key_distance": rows[0]["distance"],
            "first_key_occupancy": rows[0]["occupancy"],
        })
        if kill_times:
            kill_key = min(range(len(key_times)),
                           key=lambda i: abs(key_times[i] - kill_times[0]))
            diagnostics["effective_distance_kill"] = rows[kill_key]["distance"]
            diagnostics["kill_occupancy"] = rows[kill_key]["occupancy"]
    # fix63 quasi-dense linear keys (see _quasi_dense_key_indices).
    key_idx, interval_stats = _quasi_dense_key_indices(
        key_times, kill_times=kill_times)
    if diagnostics is not None:
        diagnostics.update({
            "key_mode": "quasi_dense_linear_fix63",
            "key_blend": KEY_BLEND,
            "dense_key_count": len(key_times),
            "key_count": len(key_idx),
            "key_times": [round(key_times[i], 3)
                          for i in key_idx],
            "key_interval_seconds": interval_stats,
        })
    # fix74: values on the quasi-dense linear grid come from
    # the internal Hermite curve (see HERMITE_* above); the
    # posted blend stays "linear" and keys are still posted
    # once -- no 60Hz sender, no smoothStep sparse keys.
    control_idx = _hermite_control_indices(
        key_times, kill_times=kill_times)
    pos_channels, pos_dev = [], 0.0
    for axis in range(3):
        channel, dev = _hermite_blend_channel(
            key_times, [p[axis] for p in positions_xyz],
            key_idx, control_idx,
            HERMITE_MAX_POSITION_DEVIATION)
        pos_channels.append(channel)
        pos_dev = max(pos_dev, dev)
    yaw_column = _unwrap_degrees([r["x"] for r in rotations])
    rot_channels, rot_dev = [], 0.0
    for dense in (yaw_column,
                  [r["y"] for r in rotations],
                  [r["z"] for r in rotations]):
        channel, dev = _hermite_blend_channel(
            key_times, dense, key_idx, control_idx,
            HERMITE_MAX_ROTATION_DEVIATION_DEG)
        rot_channels.append(channel)
        rot_dev = max(rot_dev, dev)
    fov_channel, fov_dev = _hermite_blend_channel(
        key_times, fovs, key_idx, control_idx,
        HERMITE_MAX_FOV_DEVIATION_DEG)
    if diagnostics is not None:
        diagnostics.update({
            "internal_interpolation": "hermite_fix74",
            "hermite_tension": HERMITE_TENSION,
            "hermite_control_count": len(control_idx),
            "hermite_max_position_deviation": round(pos_dev, 3),
            "hermite_max_rotation_deviation_deg": round(rot_dev, 4),
            "hermite_max_fov_deviation_deg": round(fov_dev, 4),
        })
    positions = [{
        "time": round(key_times[i], 6),
        "value": {"x": pos_channels[0][j],
                  "y": pos_channels[1][j],
                  "z": pos_channels[2][j]},
        "blend": KEY_BLEND,
    } for j, i in enumerate(key_idx)]
    rotation_keys = [{
        "time": round(key_times[i], 6),
        "value": {"x": rot_channels[0][j],
                  "y": rot_channels[1][j],
                  "z": rot_channels[2][j]},
        "blend": KEY_BLEND,
    } for j, i in enumerate(key_idx)]
    fov_keys = [{
        "time": round(key_times[i], 6),
        "value": min(SEQUENCE_FOV_MAX_DEG, max(
            SEQUENCE_FOV_MIN_DEG, fov_channel[j])),
        "blend": KEY_BLEND,
    } for j, i in enumerate(key_idx)]
    return {
        "cameraPosition": positions,
        "cameraRotation": rotation_keys,
        "fieldOfView": fov_keys,
        "playbackSpeed": [
            {"time": round(start, 6), "value": 1.0, "blend": KEY_BLEND},
            {"time": round(end, 6), "value": 1.0, "blend": KEY_BLEND},
        ],
    }


def _render_vec3(render: dict, key: str) -> tuple:
    if key not in render:
        raise RuntimeError(f"render 応答に {key} がありません（対象位置を推定できません）")
    try:
        return _finite_vec3(render[key], key)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None


def sample_target_trajectory(api, start, end, stop=None,
                             progress=lambda s: None,
                             poll_interval=0.02, timeout_margin=30.0) -> list:
    """区間を 1 倍速で再生し、対象位置の軌道 [(t, xyz), ...] を記録する。

    ``api.seek(start)`` 後 ``set_playback(paused=False, speed=1.0)`` で
    再生し、``api.playback()`` の time と ``api.render()`` の
    cameraPosition / selectionOffset から
    対象位置 = cameraPosition - selectionOffset と推定して記録する
    （この推定は実機未検証。SEQUENCE_UNVERIFIED_NOTE_JA 参照）。
    前提として、呼び出し前にカメラが対象へアタッチされ
    selectionOffset が対象基準になっていること。

    ``end`` 到達で一時停止して終了する。``stop`` が set されたら
    一時停止して RuntimeError("CANCELLED_NO_RETRY")。タイムアウト
    （区間長 + ``timeout_margin`` 秒）や必須フィールド欠落・サンプル
    不足は一時停止のうえ RuntimeError。時刻が進まないサンプルは捨てる。
    ``progress`` には進捗文字列を渡すが、試合時刻で 1 秒ごとに
    間引く（毎サンプル出すと 100 行以上になる。PC 2026-12-12）。
    """
    start = _finite_float(start, "start")
    end = _finite_float(end, "end")
    if end <= start:
        raise ValueError(f"end は start より後である必要があります: {start}..{end}")
    if poll_interval < 0 or not math.isfinite(poll_interval):
        raise ValueError(f"poll_interval が不正です: {poll_interval!r}")
    if timeout_margin < 0 or not math.isfinite(timeout_margin):
        raise ValueError(f"timeout_margin が不正です: {timeout_margin!r}")

    def pause_quietly() -> None:
        # 失敗経路では一時停止の失敗で本来の例外を潰さない。
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass

    if stop is not None and stop.is_set():
        pause_quietly()
        raise RuntimeError("CANCELLED_NO_RETRY")

    samples = []
    last_progress_t = None
    deadline = time.monotonic() + (end - start) + timeout_margin
    try:
        api.seek(start)
        api.set_playback(paused=False, speed=1.0)
        while True:
            if stop is not None and stop.is_set():
                raise RuntimeError("CANCELLED_NO_RETRY")
            if time.monotonic() > deadline:
                raise RuntimeError(
                    f"対象軌道サンプリングがタイムアウトしました"
                    f"（{start:.1f}..{end:.1f}s、猶予 {timeout_margin:.0f}s）")
            playback = api.playback()
            if not isinstance(playback, dict) or "time" not in playback:
                raise RuntimeError("playback 応答に time がありません")
            try:
                t = _finite_float(playback["time"], "playback time")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from None
            render = api.render()
            if not isinstance(render, dict):
                raise RuntimeError("render 応答が辞書ではありません")
            camera = _render_vec3(render, "cameraPosition")
            offset = _render_vec3(render, "selectionOffset")
            target = tuple(c - o for c, o in zip(camera, offset))
            if not samples or t > samples[-1][0]:
                samples.append((t, target))
                if last_progress_t is None \
                        or t - last_progress_t >= 1.0 or t >= end:
                    last_progress_t = t
                    progress(f"対象軌道サンプリング中 {t:.1f}/{end:.1f}s")
            if t >= end:
                break
            if poll_interval:
                time.sleep(poll_interval)
    except BaseException:
        pause_quietly()
        raise

    api.set_playback(paused=True, speed=1.0)
    if len(samples) < 2:
        raise RuntimeError(
            f"対象軌道サンプルが不足しています（{len(samples)} 点）")
    # fix59: drop single-sample position spikes (render/API
    # glitches); real dashes/flashes persist and are kept.
    return filter_trajectory_outliers(samples)


def _template_intensity(template) -> float:
    amp = getattr(template, "amp", None)
    if callable(amp):
        return _finite_float(amp(), "template.amp()")
    intensity = getattr(template, "intensity", "standard")
    if isinstance(intensity, str):
        return float(INTENSITY.get(intensity, 1.0))
    return _finite_float(intensity, "template.intensity")


def _rig_horizontal(initial_offset) -> tuple:
    """initial_offset の水平成分 (x, z) を正規化。無ければ (0, -1)。"""
    if initial_offset is None:
        return (0.0, -1.0)
    try:
        x, _y, z = _finite_vec3(initial_offset, "initial_offset")
    except ValueError:
        return (0.0, -1.0)
    length = math.hypot(x, z)
    if length < 1e-9:
        return (0.0, -1.0)
    return (x / length, z / length)


def _ease5(u: float) -> float:
    u = max(0.0, min(1.0, u))
    return u * u * u * (u * (u * 6.0 - 15.0) + 10.0)


class DirectionalPlan:
    """CameraPlan wrapper adding time-varying direction moves.

    Multi-angle direction takes (rise/fall, dolly-in/out, side
    tracking sweep) need elevation / distance / azimuth that
    change over the shot, which core CameraPlan has no fields
    for.  This wrapper transforms the base plan's target-relative
    offset: distance factor and elevation interpolate start->end
    with a quintic ease (zero end velocity), and the azimuth
    sweeps yaw_sweep degrees centred on the base heading.  The
    constant azimuth offset itself (opposite side / side view)
    goes through CameraPlan.third_yaw, not here.  Rotation is
    recomputed from the transformed offset (fixed_auto plans
    aim at the target centre), so position and facing never
    disagree.  Other attributes delegate to the base plan."""

    _OWN_ATTRS = frozenset({
        "_base", "_start", "_end", "_yaw_sweep",
        "_elev_start", "_elev_end", "_dist_start", "_dist_end"})

    def __init__(self, base, start, end, *, yaw_sweep=None,
                 elev_start=None, elev_end=None,
                 dist_start=None, dist_end=None):
        object.__setattr__(self, "_base", base)
        object.__setattr__(self, "_start", _finite_float(start, "start"))
        object.__setattr__(self, "_end", _finite_float(end, "end"))
        object.__setattr__(self, "_yaw_sweep",
                           None if yaw_sweep is None else
                           _finite_float(yaw_sweep, "yaw_sweep"))
        # One-sided elevation/distance means "hold that value".
        if elev_start is None:
            elev_start = elev_end
        if elev_end is None:
            elev_end = elev_start
        if dist_start is None:
            dist_start = dist_end
        if dist_end is None:
            dist_end = dist_start
        object.__setattr__(self, "_elev_start",
                           None if elev_start is None else
                           _finite_float(elev_start, "elev_start"))
        object.__setattr__(self, "_elev_end",
                           None if elev_end is None else
                           _finite_float(elev_end, "elev_end"))
        object.__setattr__(self, "_dist_start",
                           None if dist_start is None else
                           _finite_float(dist_start, "dist_start"))
        object.__setattr__(self, "_dist_end",
                           None if dist_end is None else
                           _finite_float(dist_end, "dist_end"))

    @property
    def base_plan(self):
        return object.__getattribute__(self, "_base")

    def __getattr__(self, name):
        try:
            base = object.__getattribute__(self, "_base")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(base, name)

    def __setattr__(self, name, value):
        if name in DirectionalPlan._OWN_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_base"),
                    name, value)

    def _u(self, t) -> float:
        start = object.__getattribute__(self, "_start")
        end = object.__getattribute__(self, "_end")
        if end <= start:
            return 0.0
        return _ease5((float(t) - start) / (end - start))

    def offset_at(self, t) -> tuple:
        x, y, z = _finite_vec3(self.base_plan.offset_at(t),
                               f"offset_at({t})")
        u = self._u(t)
        dist_start = object.__getattribute__(self, "_dist_start")
        if dist_start is not None:
            factor = dist_start + (
                object.__getattribute__(self, "_dist_end")
                - dist_start) * u
            x, y, z = x * factor, y * factor, z * factor
        elev_start = object.__getattribute__(self, "_elev_start")
        if elev_start is not None:
            elev = math.radians(elev_start + (
                object.__getattribute__(self, "_elev_end")
                - elev_start) * u)
            magnitude = math.sqrt(x * x + y * y + z * z)
            horizontal = math.hypot(x, z)
            if magnitude > 0 and horizontal > 1e-9:
                new_horizontal = magnitude * math.cos(elev)
                x *= new_horizontal / horizontal
                z *= new_horizontal / horizontal
                y = magnitude * math.sin(elev)
        yaw_sweep = object.__getattribute__(self, "_yaw_sweep")
        if yaw_sweep:
            angle = math.radians((u - 0.5) * yaw_sweep)
            c, s = math.cos(angle), math.sin(angle)
            x, z = x * c - z * s, x * s + z * c
        return (x, y, z)

    def rotation_at(self, t):
        if self.base_plan.rotation_at(t) is None:
            return None
        from core.camera_tuning import target_center_rotation
        return target_center_rotation(self.offset_at(t))

    def fov_at(self, t) -> float:
        return self.base_plan.fov_at(t)


def make_camera_plan(template, player, kills, start, end,
                     initial_offset=None):
    """Template 互換オブジェクトから sequence 用 CameraPlan を組み立てる。

    ``template`` は style / intensity（amp() があれば優先）/ motion_arc /
    motion_dolly / motion_profile / third_dist / third_elev / dist_scale /
    scene_keyframes / smart_composition 属性を持つ。``player`` は team
    属性、``kills`` は time 属性の列。RigInfo(mode="fps", third=True,
    h=initial_offset の水平成分を正規化したもの、無ければ (0, -1)) を
    付け、camera_control_mode="fixed_auto" をインスタンス属性として
    設定する（速度 1.0 固定・FOV 補正が効く）。kill_time は最初の
    キル時刻、kill_times は全キル時刻。キルが無ければ kill_time は
    区間中央、kill_times は空。scene_keyframes は tuple 化する。
    third_yaw（方位オフセット。反対側 180／横 ±90）はそのまま渡し、
    時間変化する方向指定（yaw_sweep / elev_start / elev_end /
    dist_start / dist_end 属性）があれば DirectionalPlan で包む。
    """
    kill_times = tuple(
        _finite_float(kill.time, "kill.time") for kill in (kills or ()))
    if kill_times:
        kill_time = kill_times[0]
    else:
        kill_time = (_finite_float(start, "start")
                     + _finite_float(end, "end")) / 2.0
    plan = CameraPlan(
        style=getattr(template, "style", "cinema"),
        intensity=_template_intensity(template),
        kill_time=kill_time,
        kill_times=kill_times,
        # fix63: unit scale, always.  The template dist_scale
        # (0.8) stacked with preset/directional push factors
        # and the occupancy ceiling to make 1842 too close;
        # distance is decided once by the solver band.
        dist_scale=1.0,
        rig=RigInfo(mode="fps", third=True, h=_rig_horizontal(initial_offset)),
        # fix59: missing third_elev defaults to the 40deg
        # anti-bury floor (was 28, below the floor); an
        # explicit template value (incl. low-angle takes) is
        # preserved and the sequence floor still applies to
        # normal-height takes in build_sequence_keyframes.
        third_elev=float(getattr(template, "third_elev", None)
                         or MIN_ELEVATION_DEG),
        third_dist=float(getattr(template, "third_dist", 1400.0)),
        third_yaw=float(getattr(template, "third_yaw", 0.0) or 0.0),
        motion_arc=float(getattr(template, "motion_arc", 0.0)),
        motion_dolly=float(getattr(template, "motion_dolly", 0.0)),
        motion_profile=getattr(template, "motion_profile", "cinematic"),
        scene_keyframes=tuple(getattr(template, "scene_keyframes", None) or ()),
        smart_composition=bool(getattr(template, "smart_composition", False)),
        team=getattr(player, "team", None) or "ORDER",
    )
    plan.camera_control_mode = "fixed_auto"
    # fix63: no FOV bonus; build clamps plan FOV to 55-60.
    plan.fov_bonus = SEQUENCE_FOV_BONUS
    # Directional distance factors are dropped on purpose
    # (fix63 multiplier consolidation); yaw/elevation moves
    # still apply.
    directional = {key: getattr(template, key, None) for key in
                   ("yaw_sweep", "elev_start", "elev_end")}
    if any(value is not None for value in directional.values()):
        return DirectionalPlan(plan, start, end, **directional)
    return plan


def clear_camera_selection(api):
    """Detach the engine follow camera before recording (fix63).

    1842 root cause (Claude): the manual top camera stayed
    attached to the selected champion while the sequence also
    drove the camera; the two fought and produced single-frame
    garbage at the same timestamps in every take.  Clearing
    means selectionName="" (no selection), cameraAttached=
    False, and cameraMode="fps" -- not "top", because top is
    the follow-camera mode that re-attaches to a selection;
    a detached fps camera has nothing to fight the sequence
    with.  Returns the previous {selectionName, cameraMode,
    cameraAttached} for restore_camera_selection(), or None
    when the previous state could not be read (restore then
    falls back to the caller's manual-camera restore).
    Raises if the clear write itself fails: filming with a
    known-competing camera is worse than falling back."""
    saved = None
    try:
        state = api.render()
        if isinstance(state, dict):
            saved = {key: state.get(key) for key in
                     ("selectionName", "cameraMode",
                      "cameraAttached")}
    except Exception:
        saved = None
    api.set_render(selectionName="", cameraAttached=False,
                   cameraMode="fps")
    return saved


def restore_camera_selection(api, saved):
    """Restore the selection state clear_camera_selection saved.

    No-op (returns False) when ``saved`` is None/empty, so the
    caller can fall back to its manual-camera restore."""
    if not isinstance(saved, dict) or not saved.get("selectionName"):
        return False
    api.set_render(
        selectionName=saved["selectionName"],
        cameraMode=saved.get("cameraMode") or "top",
        cameraAttached=bool(saved.get("cameraAttached")))
    return True


class SequenceApiProxy:
    """実 api を包み、sequence 撮影中の姿勢書込みだけを落とすプロキシ。

    fix63: sequence はショット開始時にちょうど 1 回だけ送信し、
    途中では解除も再 POST もしない。送信タイミングは再生中の
    最初の姿勢書込み（撮影本体の基準取得が終わり Director が
    動き出した時点。基準取得前に POST すると top/fps 読み戻しが
    sequence 固定カメラを読んで撮影が成立しなかった PC 実測
    2026-12-12）。送信直前に ``clear_camera_selection`` で選択を
    外す（top+選択を残さない）。一時停止・再開・一時停止中の
    render/姿勢書込みでは解除しない（fix62 の pause 時 {} POST と
    resume 時再 POST が競合の温床だった）。sequence 送信後は
    再生中・一時停止中を問わず姿勢キーを落とし続け、HUD 等は通す。
    終了後の解除と選択復元は呼び出し側が
    ``clear_sequence`` + ``restore_selection()`` で行う。

    ``suppressed_writes`` は姿勢キーを落とした set_render の回数、
    ``sequence_posts`` は sequence を POST した回数（0 か 1）。
    その他の属性アクセスは実 api へ委譲する。
    """

    _OWN_ATTRS = frozenset({
        "_api", "_playing", "suppressed_writes",
        "_sequence", "_sequence_active", "sequence_posts",
        "_saved_selection",
    })

    def __init__(self, api, sequence=None):
        object.__setattr__(self, "_api", api)
        object.__setattr__(self, "_playing", False)
        object.__setattr__(self, "suppressed_writes", 0)
        object.__setattr__(self, "_sequence", sequence)
        object.__setattr__(self, "_sequence_active", False)
        object.__setattr__(self, "sequence_posts", 0)
        object.__setattr__(self, "_saved_selection", None)

    @property
    def api(self):
        """包んでいる実 api。"""
        return object.__getattribute__(self, "_api")

    @property
    def playing(self) -> bool:
        """set_playback(paused=False) 後〜(paused=True) 前の間 True。"""
        return object.__getattribute__(self, "_playing")

    @property
    def sequence_active(self) -> bool:
        """sequence を POST 済みで未解除の間 True。"""
        return object.__getattribute__(self, "_sequence_active")

    @property
    def saved_selection(self):
        """送信直前に保存した選択状態（復元用）。"""
        return object.__getattribute__(self, "_saved_selection")

    def _post_sequence_once(self):
        """POST the sequence once; True when it is active after.

        With no sequence (None/empty) nothing is posted and
        False is returned, so the caller must NOT suppress
        pose writes -- suppressing them with no sequence
        active would freeze the camera at its baseline."""
        sequence = object.__getattribute__(self, "_sequence")
        if not sequence:
            return False
        if self.sequence_active:
            return True
        # Clear the competing follow camera first, then POST
        # exactly once for this shot.  A failed clear/POST
        # propagates and the caller falls back to conventional
        # filming -- never film sequence+selection together.
        saved = clear_camera_selection(self.api)
        object.__setattr__(self, "_saved_selection", saved)
        self.api.post("/replay/sequence", sequence)
        object.__setattr__(self, "_sequence_active", True)
        object.__setattr__(
            self, "sequence_posts", self.sequence_posts + 1)
        return True

    def restore_selection(self):
        """Restore the pre-shot selection state, if saved."""
        return restore_camera_selection(
            self.api, self.saved_selection)

    def __getattr__(self, name):
        try:
            api = object.__getattribute__(self, "_api")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(api, name)

    def __setattr__(self, name, value):
        if name in SequenceApiProxy._OWN_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_api"), name, value)

    def set_playback(self, **kw):
        # Pause/resume never clears or re-posts the sequence
        # (fix63): it stays posted for the whole shot.
        result = self.api.set_playback(**kw)
        if kw.get("paused") is False:
            object.__setattr__(self, "_playing", True)
        elif kw.get("paused") is True:
            object.__setattr__(self, "_playing", False)
        return result

    def set_render(self, **kw):
        if not self.sequence_active:
            if self.playing and POSE_RENDER_KEYS & kw.keys():
                # First director pose write while playing:
                # baseline acquisition is done, so clear the
                # selection and post the sequence once, then
                # suppress this and every later pose write.
                # No sequence to post -> pose writes pass
                # through untouched (conventional filming);
                # never swallow them with nothing active.
                if not self._post_sequence_once():
                    return self.api.set_render(**kw)
                object.__setattr__(
                    self, "suppressed_writes",
                    self.suppressed_writes + 1)
                kept = {k: v for k, v in kw.items()
                        if k not in POSE_RENDER_KEYS}
                if not kept:
                    return None
                return self.api.set_render(**kept)
            # Pre-shot baseline writes pass through untouched.
            return self.api.set_render(**kw)
        kept = {k: v for k, v in kw.items()
                if k not in POSE_RENDER_KEYS}
        if len(kept) != len(kw):
            object.__setattr__(
                self, "suppressed_writes",
                self.suppressed_writes + 1)
        if not kept:
            return None
        return self.api.set_render(**kept)

    def post(self, path, body):
        result = self.api.post(path, body)
        if path == "/replay/sequence" and not body:
            object.__setattr__(self, "_sequence_active", False)
        return result

    def __repr__(self):
        return (f"SequenceApiProxy({self.api!r}, playing={self.playing}, "
                f"suppressed_writes={self.suppressed_writes})")


# fix66 conventional-camera send throttle (2357 reviews:
# effective 10-42fps, duplicates 34-82% -- the 60Hz HTTP pose
# writes themselves load the client/capture path, so poses
# arrive late and frames repeat).  Conventional filming now
# sends pose writes at 15-30Hz and skips micro-changes; the
# game interpolates/holds between sends.  Structural writes
# (selection/mode/attach, HUD) are never throttled, and
# pre-shot baseline writes (not playing) pass untouched so
# rig acquisition is unchanged.
CAMERA_SEND_HZ_DEFAULT = 20.0
CAMERA_SEND_HZ_MIN = 15.0
CAMERA_SEND_HZ_MAX = 30.0
_SEND_HZ_ENV_VAR = "MONTAGE_CAMERA_SEND_HZ"
#: Pose keys subject to throttling (subset of POSE_RENDER_KEYS).
THROTTLED_POSE_KEYS = frozenset({
    "selectionOffset", "cameraRotation", "fieldOfView"})
#: Micro-change thresholds: below these a resend cannot move
#: the picture visibly, so it is skipped at any cadence.
POSE_OFFSET_EPSILON = 3.0  # world units
POSE_ROTATION_EPSILON = 0.05  # degrees per axis
POSE_FOV_EPSILON = 0.05


def camera_send_hz(env=None):
    """Configured conventional pose-send rate, or None=off.

    ``MONTAGE_CAMERA_SEND_HZ``: unset/invalid -> 20Hz;
    numeric values clamp to 15-30Hz; "0"/"off"/"false"
    disables throttling (legacy 60Hz writes, for A/B)."""
    source = os.environ if env is None else env
    raw = source.get(_SEND_HZ_ENV_VAR)
    if raw is None or str(raw).strip() == "":
        return CAMERA_SEND_HZ_DEFAULT
    text = str(raw).strip().lower()
    if text in ("0", "off", "false", "no"):
        return None
    try:
        value = float(text)
    except ValueError:
        return CAMERA_SEND_HZ_DEFAULT
    if not math.isfinite(value) or value <= 0:
        return None
    return max(CAMERA_SEND_HZ_MIN,
               min(CAMERA_SEND_HZ_MAX, value))


def _pose_vector(kw):
    """(offset tuple|None, rotation tuple|None, fov|None)."""
    def vec(value):
        if isinstance(value, dict):
            try:
                return tuple(float(value[a]) for a in "xyz")
            except (KeyError, TypeError, ValueError):
                return None
        return None
    fov = kw.get("fieldOfView")
    try:
        fov = float(fov) if fov is not None else None
    except (TypeError, ValueError):
        fov = None
    return (vec(kw.get("selectionOffset")),
            vec(kw.get("cameraRotation")), fov)


def _pose_is_micro(last_pose, pose):
    """True when every present channel moved < epsilon."""
    if last_pose is None:
        return False
    last_off, last_rot, last_fov = last_pose
    off, rot, fov = pose
    if off is not None:
        if last_off is None or math.sqrt(sum(
                (a - b) ** 2
                for a, b in zip(off, last_off))) \
                >= POSE_OFFSET_EPSILON:
            return False
    if rot is not None:
        if last_rot is None or any(
                abs(a - b) >= POSE_ROTATION_EPSILON
                for a, b in zip(rot, last_rot)):
            return False
    if fov is not None:
        if last_fov is None or abs(fov - last_fov) \
                >= POSE_FOV_EPSILON:
            return False
    return True


def camera_send_decision(last_sent_at, last_pose, now, pose,
                         hz):
    """Pure throttle decision: (send, reason).

    reason is "send" / "throttled" / "micro_change" /
    "disabled" / "first".  Micro-changes skip even when the
    interval elapsed; otherwise sends are at most ``hz``."""
    if hz is None:
        return True, "disabled"
    if last_sent_at is None:
        return True, "first"
    if _pose_is_micro(last_pose, pose):
        return False, "micro_change"
    if now - last_sent_at < 1.0 / hz:
        return False, "throttled"
    return True, "send"


class ThrottledCameraProxy:
    """Wrap the real api for conventional (per-frame) filming.

    fix66 replacement for raw 60Hz pose writes: while playing,
    pose set_render calls are throttled to ``hz`` (default
    from ``camera_send_hz()``, 15-30Hz) and micro-changes are
    skipped.  The latest throttled pose is kept pending and
    flushed on pause, so the final pose is never lost.
    Non-pose keys in a throttled call still go through
    immediately.  Everything else delegates to the real api.
    ``diagnostics`` records sent/skipped counts for the take
    QA / camera diagnostics JSON."""

    _OWN_ATTRS = frozenset({
        "_api", "_hz", "_clock", "_playing", "_last_sent_at",
        "_last_pose", "_pending", "sent_writes",
        "skipped_throttled", "skipped_micro"})

    def __init__(self, api, hz="env", clock=None):
        object.__setattr__(self, "_api", api)
        object.__setattr__(
            self, "_hz", camera_send_hz() if hz == "env" else hz)
        object.__setattr__(self, "_clock", clock or time.monotonic)
        object.__setattr__(self, "_playing", False)
        object.__setattr__(self, "_last_sent_at", None)
        object.__setattr__(self, "_last_pose", None)
        object.__setattr__(self, "_pending", None)
        object.__setattr__(self, "sent_writes", 0)
        object.__setattr__(self, "skipped_throttled", 0)
        object.__setattr__(self, "skipped_micro", 0)

    @property
    def api(self):
        return object.__getattribute__(self, "_api")

    @property
    def hz(self):
        return object.__getattribute__(self, "_hz")

    @property
    def diagnostics(self):
        return {
            "mode": "throttled_conventional",
            "send_hz": self.hz,
            "sent_pose_writes": self.sent_writes,
            "skipped_throttled": self.skipped_throttled,
            "skipped_micro_change": self.skipped_micro}

    def __getattr__(self, name):
        try:
            api = object.__getattribute__(self, "_api")
        except AttributeError:
            raise AttributeError(name) from None
        return getattr(api, name)

    def __setattr__(self, name, value):
        if name in ThrottledCameraProxy._OWN_ATTRS:
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_api"),
                    name, value)

    def _send_pose(self, kw, now):
        object.__setattr__(self, "_last_sent_at", now)
        object.__setattr__(self, "_last_pose", _pose_vector(kw))
        object.__setattr__(self, "_pending", None)
        object.__setattr__(self, "sent_writes",
                           self.sent_writes + 1)
        return self.api.set_render(**kw)

    def flush(self):
        """Send the pending throttled pose, if any."""
        pending = object.__getattribute__(self, "_pending")
        if pending is None:
            return None
        return self._send_pose(pending, self._clock())

    def set_playback(self, **kw):
        if kw.get("paused") is True:
            # Never lose the final pose to the throttle.
            self.flush()
        result = self.api.set_playback(**kw)
        if kw.get("paused") is False:
            object.__setattr__(self, "_playing", True)
        elif kw.get("paused") is True:
            object.__setattr__(self, "_playing", False)
        return result

    def set_render(self, **kw):
        pose_keys = THROTTLED_POSE_KEYS & kw.keys()
        playing = object.__getattribute__(self, "_playing")
        if not pose_keys or not playing or self.hz is None:
            if pose_keys:
                object.__setattr__(self, "_last_sent_at",
                                   self._clock())
                object.__setattr__(self, "_last_pose",
                                   _pose_vector(kw))
                object.__setattr__(self, "sent_writes",
                                   self.sent_writes + 1)
            return self.api.set_render(**kw)
        now = self._clock()
        send, reason = camera_send_decision(
            object.__getattribute__(self, "_last_sent_at"),
            object.__getattribute__(self, "_last_pose"),
            now, _pose_vector(kw), self.hz)
        if send:
            return self._send_pose(kw, now)
        if reason == "micro_change":
            object.__setattr__(self, "skipped_micro",
                               self.skipped_micro + 1)
        else:
            object.__setattr__(self, "skipped_throttled",
                               self.skipped_throttled + 1)
            object.__setattr__(self, "_pending", dict(kw))
        kept = {k: v for k, v in kw.items()
                if k not in THROTTLED_POSE_KEYS}
        if not kept:
            return None
        return self.api.set_render(**kept)

    def __repr__(self):
        return (f"ThrottledCameraProxy({self.api!r}, "
                f"hz={self.hz}, sent={self.sent_writes}, "
                f"skipped={self.skipped_throttled}"
                f"+{self.skipped_micro})")


def post_sequence(api, sequence):
    """キーフレーム列を /replay/sequence へ POST する。例外は伝播。"""
    return api.post("/replay/sequence", sequence)


def clear_sequence(api):
    """空オブジェクトの POST で sequence を解除する。例外は伝播。"""
    return api.post("/replay/sequence", {})
