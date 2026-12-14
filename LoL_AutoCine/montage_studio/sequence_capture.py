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
   を渡す。プロキシは再生中の最初の姿勢書込みで sequence を POST し、
   以後の姿勢 set_render を落とすので、sequence の補間と 60Hz 書込みが
   競合しない。HUD 等の書込みはそのまま通る。一時停止で解除する。
3. 撮影終了後（成功・失敗とも）に ``clear_sequence`` で解除する。
   どこかで例外が出たら中央が従来方式へフォールバックする。
"""
from __future__ import annotations

import bisect
import math
import os
import time

from core.camera import INTENSITY, CameraPlan, RigInfo

__all__ = [
    "SEQUENCE_UNVERIFIED_NOTE_JA",
    "CAMERA_CURVE_PRESETS",
    "DirectionalPlan",
    "SequenceApiProxy",
    "build_sequence_keyframes",
    "limit_effective_distances",
    "choose_camera_curve_preset",
    "clear_sequence",
    "keyframe_smoothness",
    "make_camera_plan",
    "post_sequence",
    "sample_target_trajectory",
    "sequence_enabled",
    "smooth_trajectory",
    "victim_focus_weight",
    "victim_max_focus_weight",
    "filter_trajectory_outliers",
    "framing_required_distance",
    "FINALE_SMOOTH_SIGMA_SECONDS",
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
TARGET_SMOOTH_SIGMA_SECONDS = 0.11
#: fix38: finale trajectory smoothing is stronger (19:00
#: finale reversal/jump was the worst of every shot).
FINALE_SMOOTH_SIGMA_SECONDS = 0.22
#: キーフレーム間隔の既定。0.1 秒だとゲーム側の線形補間で速度が
#: 0.1 秒ごとに段差になる。1/30 秒に密化し、滑らかな曲線上の点を
#: 渡すことで速度の段差を約 1/3 にする（fix36）。
KEY_STEP_SECONDS = 1.0 / 30.0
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
#: * ``push_in`` （寄り強め）: distance eases to 88% and the
#:   FOV swing is amplified 1.25x around its mean, with
#:   lighter FOV smoothing so the push reads; for hot /
#:   multi-kill scenes.
#: * ``linger`` （余韻長め）: finale-strength target smoothing
#:   (0.17s, the fix38 finale value), distance eases out to
#:   106% and the FOV swing is damped to 0.85x, so the last
#:   shot settles instead of still travelling at the cut.
#:
#: ``dist_end`` is the distance factor at the shot end (1.0 at
#: the start, quintic-eased, so no velocity step at either
#: boundary).  ``fov_gain`` scales (fov - mean_fov).
CAMERA_CURVE_PRESETS = {
    "standard": {
        "label_ja": "標準",
        "target_sigma": TARGET_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.04,
        "rotation_sigma": 0.05,
        "fov_sigma": 0.10,
        "dist_end": 1.0,
        "fov_gain": 1.0,
    },
    "smooth": {
        "label_ja": "滑らか",
        "target_sigma": 0.15,
        "position_sigma": 0.07,
        "rotation_sigma": 0.08,
        "fov_sigma": 0.14,
        "dist_end": 1.0,
        "fov_gain": 0.9,
    },
    "push_in": {
        "label_ja": "寄り強め",
        "target_sigma": TARGET_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.04,
        "rotation_sigma": 0.05,
        "fov_sigma": 0.06,
        "dist_end": 0.88,
        "fov_gain": 1.25,
    },
    "linger": {
        "label_ja": "余韻長め",
        "target_sigma": FINALE_SMOOTH_SIGMA_SECONDS,
        "position_sigma": 0.09,
        "rotation_sigma": 0.10,
        "fov_sigma": 0.18,
        "dist_end": 1.03,
        "fov_gain": 0.85,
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
VICTIM_DISTANCE_FREE_SEPARATION = 550.0  # fix58: was 350 (pullback stacked into zoom jump, PC 1013)
VICTIM_DISTANCE_PER_UNIT = 1.0 / 1600.0  # fix58: was 1/900
VICTIM_DISTANCE_MAX_FACTOR = 1.35  # fix58: was 1.9
# Foreground occlusion (1610: trees/grass ate 30-50% of frame at
# low elevation; 1055: camera buried in tree/wall, subject lost):
# normal/replay-only takes never go below this.
MIN_ELEVATION_DEG = 40.0  # fix59 A1: was 36 (fix58); 1055 anti-bury
# fix54 kill push-in (other-AI harsh reviews: subject ~10% of
# frame height at the kill, target 25-35%; but fix46's globally
# closer distance was itself harshly rejected and reverted in
# fix49).  So distance only closes around the kill itself:
# full distance in travel, KILL_PUSH_IN_FACTOR at the kill,
# eased in from 0.8s before, held to +0.5s, back out by +1.4s.
# Victim pull-back still multiplies on top, so a separated
# victim stays in frame.  Near the kill the elevation floor
# also rises (occlusion: rock/terrain ate the subject in 2113).
KILL_PUSH_IN_FACTOR = 0.82
KILL_PUSH_IN_RAMP = (-1.6, -0.2)  # fix58: was (-0.8,-0.1), too abrupt stacked
KILL_PUSH_IN_HOLD_END = 0.5
KILL_PUSH_IN_OUT_END = 1.4
KILL_OCCLUSION_ELEVATION_BONUS_DEG = 4.0  # fix59 A1: was 2 (kill floor ~44deg)


def kill_push_in_weight(t, kill_time):
    """0 in travel, 1 across the kill (smoothstep edges)."""
    rel = float(t) - float(kill_time)
    a, b = KILL_PUSH_IN_RAMP
    if rel <= a or rel >= KILL_PUSH_IN_OUT_END:
        return 0.0
    if rel < b:
        return _ease01((rel - a) / (b - a))
    if rel <= KILL_PUSH_IN_HOLD_END:
        return 1.0
    return 1.0 - _ease01((rel - KILL_PUSH_IN_HOLD_END)
                         / (KILL_PUSH_IN_OUT_END
                            - KILL_PUSH_IN_HOLD_END))


def kill_distance_factor(t, kill_times):
    """Distance multiplier from the strongest nearby kill."""
    weight = max((kill_push_in_weight(t, k) for k in kill_times),
                 default=0.0)
    return 1.0 - (1.0 - KILL_PUSH_IN_FACTOR) * weight, weight


# fix58 composite distance limiter (PC 1013 camera bug): five or
# six eased multipliers stack (core descent, DirectionalPlan
# dist, victim pullback, kill push-in, scene zoom, preset
# dist_end) and their product changed by -42% in 0.5s mid-shot.
# Whatever the individual curves do, the COMPOSITE effective
# distance may not change faster than this log rate, and the
# shot may not start more than this ratio farther than the kill
# framing (subject was ~9% of frame height at shot start).
DISTANCE_LOG_RATE_MAX = 0.25       # fix59 A5: was 0.35 |d ln d / dt|/s
START_KILL_DISTANCE_RATIO_MAX = 1.25  # fix59 A5: was 1.35
# fix59 A2 anti-bury distance floor at the kill: the composite
# effective distance may not close below this around a kill, so
# the camera cannot end up inside the tree/wall next to the
# subject (1055).  Replay-only takes are framed closer by
# design, so their floor is slightly lower; live_capture passes
# it explicitly for "-replayonly" entries.
KILL_DISTANCE_FLOOR = 720.0
REPLAYONLY_KILL_DISTANCE_FLOOR = 700.0
# Absolute floor at every key (external review, ~700-750;
# deliberately NOT 1100 -- the subject is already only
# 5-15% of frame height, so a higher floor would shrink it
# further).  No keyframe may close inside 700 units, kill
# or not, so the camera cannot sit inside foreground
# geometry during travel either.
ABSOLUTE_DISTANCE_FLOOR = 700.0
# Look-at height offset: aim at chest height (+110 units)
# instead of the ground point, so the champion sits centred
# rather than in the upper half of frame.  Applied to the
# rotation aim point only; camera position/elevation floor
# are unchanged.
FOCUS_HEIGHT_OFFSET = 100.0
# Absolute camera height floor (offset y) for normal-height
# takes, separate from the elevation floor: at the 720 kill
# distance / 44deg the offset height is only ~500, inside
# tree-canopy height.  900-1000 (one review) is geometrically
# incompatible with the 720 floor + occupancy (it would force
# distance >1250 or elevation >60deg), so 550 is the safe
# subset: kill elevation rises to ~49deg at 720 distance.
# Explicit low-angle takes (min_elevation_deg=None) are
# exempt; their floor belongs to the multiangle params.
MIN_CAM_HEIGHT_ABS = 550.0
# Narrow-FOV option: cap FOV at this and scale distance by
# tan(fov/2)/tan(cap/2) so framing/occupancy are unchanged
# while the camera sits farther from foreground geometry.
NARROW_FOV_DEG = 45.0
# Full floor across this window (seconds rel. kill); outside it
# the floor decays at the distance log-rate limit, so enforcing
# it can never itself create a zoom jump.
KILL_DISTANCE_FLOOR_HOLD = (-0.5, 0.5)
# fix59 A6: orbit/yaw rate cap for sequence keyframes.  Normal
# orbiting is a few deg/s; 25 deg/s only bites on pathological
# sweeps / target dashes that read as a spin (1055).
YAW_RATE_MAX_DEG_PER_SEC = 25.0
# fix59 A7 camera stillness across the kill: inside +-0.25s the
# distance and yaw change rates are reduced well below the
# general caps, so the kill moment itself is settled.
KILL_STILLNESS_HALF_WINDOW = 0.25
KILL_STILLNESS_DISTANCE_LOG_RATE_MAX = 0.08
KILL_STILLNESS_YAW_RATE_MAX_DEG_PER_SEC = 8.0
# External-review additions (fix59): screen-space framing
# solve + occupancy targets.  Hero and victim are projected
# onto the camera right/up axes and the distance is pulled
# back (never pushed in) so both stay inside the inner 80%
# of the frame -- this is also the spread-based dynamic
# distance clamp: multiplied distance factors (dist_scale x
# preset x kill push-in) can no longer close the camera past
# what the hero-victim spread allows.  Occupancy targets are
# recorded in diagnostics as estimates only: at the 720 kill
# floor with a ~190-unit champion they are not reachable by
# closing in, and anti-bury wins that trade-off.
FRAMING_INNER_FRACTION = 0.8
FRAMING_SOLVE_MAX_FACTOR = 1.6
FRAMING_SUBJECT_RADIUS = 90.0
FRAME_ASPECT = 16.0 / 9.0
SUBJECT_HEIGHT_UNITS = 190.0
OCCUPANCY_TARGET_NORMAL = (0.25, 0.35)
OCCUPANCY_TARGET_KILL = (0.35, 0.45)
CENTER_OFFSET_TARGET_MAX = 0.05
# Elevation / look-at rate caps on the final keyframes
# (yaw caps are above).  Stillness-window values apply
# within +-0.25s of a kill.
ELEVATION_RATE_MAX_DEG_PER_SEC = 15.0
KILL_STILLNESS_ELEVATION_RATE_MAX_DEG_PER_SEC = 5.0
LOOK_AT_OFFSET_RATE_MAX_UNITS_PER_SEC = 600.0
KILL_STILLNESS_LOOK_AT_OFFSET_RATE_MAX_UNITS_PER_SEC = 250.0
# fix58: sequence-path FOV bonus (conventional keeps +8 in core).
SEQUENCE_FOV_BONUS = 2.0


def _interval_rates(times, kill_times):
    """Per-interval distance log-rate caps (fix59 A7).

    ``rates[i]`` caps the change between key i-1 and key i.
    Inside the kill stillness window (+-0.25s, judged by the
    interval midpoint) the cap drops to the stillness rate;
    everywhere else it is the general A5 cap."""
    kills = [float(k) for k in (kill_times or ())]
    rates = []
    for i in range(1, len(times)):
        mid = 0.5 * (times[i - 1] + times[i])
        if any(abs(mid - k) <= KILL_STILLNESS_HALF_WINDOW
               for k in kills):
            rates.append(KILL_STILLNESS_DISTANCE_LOG_RATE_MAX)
        else:
            rates.append(DISTANCE_LOG_RATE_MAX)
    return rates


def _limit_log_distance(times, logd, rate):
    """Largest rate-limited minorant of logd (forward-backward).

    Forward pass caps rises, backward pass caps falls by
    starting the descent earlier; values only ever move down,
    so a sudden zoom-in becomes an earlier, gentler close-in
    and the kill framing itself is preserved.  ``rate`` is a
    scalar cap or a per-interval cap list (fix59 A7 stillness).
    """
    if isinstance(rate, (list, tuple)):
        rates = list(rate)
    else:
        rates = [float(rate)] * max(0, len(logd) - 1)
    y = list(logd)
    for i in range(1, len(y)):
        cap = y[i - 1] + rates[i - 1] * (times[i] - times[i - 1])
        if y[i] > cap:
            y[i] = cap
    for i in range(len(y) - 2, -1, -1):
        cap = y[i + 1] + rates[i] * (times[i + 1] - times[i])
        if y[i] > cap:
            y[i] = cap
    return y


def _smooth_log_distance(logd):
    """One light [1,2,1]/4 pass (endpoints unchanged)."""
    if len(logd) < 3:
        return list(logd)
    out = list(logd)
    for i in range(1, len(logd) - 1):
        out[i] = (logd[i - 1] + 2.0 * logd[i] + logd[i + 1]) / 4.0
    return out


def _kill_floor_log(times, kills, floor):
    """Log-distance floor profile around each kill (fix59 A2).

    Full ``floor`` across KILL_DISTANCE_FLOOR_HOLD, decaying
    outside it at DISTANCE_LOG_RATE_MAX in log space.  The
    profile is flat inside the stillness window and never
    slopes faster than the interval rate caps, so taking
    max(limited, profile) keeps the composite rate-limited
    (max of two functions obeying the same slope caps)."""
    log_floor = math.log(floor)
    lo, hi = KILL_DISTANCE_FLOOR_HOLD
    profile = []
    for t in times:
        best = None
        for kill in kills:
            rel = t - kill
            outside = max(lo - rel, rel - hi, 0.0)
            value = log_floor - DISTANCE_LOG_RATE_MAX * outside
            best = value if best is None else max(best, value)
        profile.append(best)
    return profile


def limit_effective_distances(times, distances, kill_times=None,
                              kill_distance_floor=KILL_DISTANCE_FLOOR,
                              absolute_distance_floor=ABSOLUTE_DISTANCE_FLOOR):
    """Rate-limit composite effective distances (fix58/59).

    Returns (limited_distances, diagnostics dict).  Enforces
    |d ln d/dt| <= DISTANCE_LOG_RATE_MAX (fix59 A5, reduced to
    the stillness rate within +-0.25s of a kill, A7) and, when
    kill times are given, start/kill distance ratio <=
    START_KILL_DISTANCE_RATIO_MAX by lowering the pre-kill
    distances (never by pushing the kill framing out), plus
    the A2 kill-time distance floor: near a kill the effective
    distance is raised to at least ``kill_distance_floor``
    (720 normal / 700 replay-only; None or <=0 disables).
    """
    times = [float(t) for t in times]
    dist = [max(1.0, float(d)) for d in distances]
    if len(times) != len(dist) or not dist:
        raise ValueError("times/distances length mismatch")
    kills = [float(k) for k in (kill_times or ())
             if times[0] - 1e-9 <= float(k) <= times[-1] + 1e-9]
    rates = _interval_rates(times, kills)
    logd = [math.log(d) for d in dist]
    logd = _limit_log_distance(times, logd, rates)
    logd = _smooth_log_distance(logd)
    logd = _limit_log_distance(times, logd, rates)
    kill_index = None
    if kills:
        kill_index = min(range(len(times)),
                         key=lambda i: abs(times[i] - kills[0]))
        for _ in range(2):
            cap = logd[kill_index] + math.log(
                START_KILL_DISTANCE_RATIO_MAX)
            capped = [min(v, cap) if times[i] <= kills[0] else v
                      for i, v in enumerate(logd)]
            logd = _limit_log_distance(times, capped, rates)
    floor = None
    floor_applied_keys = 0
    absolute_floor = None
    if absolute_distance_floor:
        try:
            absolute_value = float(absolute_distance_floor)
        except (TypeError, ValueError):
            absolute_value = 0.0
        if absolute_value > 0 and math.isfinite(absolute_value):
            absolute_floor = absolute_value
            log_absolute = math.log(absolute_floor)
            logd = [max(v, log_absolute) for v in logd]
    if kills and kill_distance_floor:
        try:
            floor_value = float(kill_distance_floor)
        except (TypeError, ValueError):
            floor_value = 0.0
        if floor_value > 0 and math.isfinite(floor_value):
            floor = floor_value
            profile = _kill_floor_log(times, kills, floor)
            raised = []
            for value, minimum in zip(logd, profile):
                if minimum is not None and value < minimum:
                    floor_applied_keys += 1
                    raised.append(minimum)
                else:
                    raised.append(value)
            logd = raised
    limited = [math.exp(v) for v in logd]
    max_rate = 0.0
    for i in range(1, len(times)):
        dt = times[i] - times[i - 1]
        if dt > 0:
            max_rate = max(max_rate,
                           abs(logd[i] - logd[i - 1]) / dt)
    diag = {
        "effective_distance_start": round(limited[0], 1),
        "effective_distance_kill": (
            round(limited[kill_index], 1)
            if kill_index is not None else None),
        "effective_distance_min": round(min(limited), 1),
        "effective_distance_max_log_rate": round(max_rate, 4),
        "start_kill_distance_ratio": (
            round(limited[0] / limited[kill_index], 4)
            if kill_index is not None else None),
        "distance_log_rate_max": DISTANCE_LOG_RATE_MAX,
        "kill_stillness_distance_log_rate_max":
            KILL_STILLNESS_DISTANCE_LOG_RATE_MAX,
        "kill_distance_floor": floor,
        "kill_distance_floor_applied_keys": floor_applied_keys,
        "absolute_distance_floor": absolute_floor,
    }
    return limited, diag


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


def victim_distance_factor(separation, weight):
    """Pull-back factor so both champions fit at the kill."""
    extra = max(0.0, float(separation)
                - VICTIM_DISTANCE_FREE_SEPARATION)
    full = min(VICTIM_DISTANCE_MAX_FACTOR,
               1.0 + extra * VICTIM_DISTANCE_PER_UNIT)
    share = max(0.0, min(1.0, weight / VICTIM_MAX_FOCUS_WEIGHT))
    return 1.0 + (full - 1.0) * share


def _raise_elevation(offset, min_deg):
    """Raise offset elevation to min_deg, preserving magnitude."""
    if not min_deg:
        return offset
    x, y, z = offset
    magnitude = math.sqrt(x * x + y * y + z * z)
    horizontal = math.hypot(x, z)
    if magnitude <= 0 or horizontal <= 1e-9:
        return offset
    elev = math.degrees(math.atan2(y, horizontal))
    if elev >= min_deg:
        return offset
    rad = math.radians(min_deg)
    new_horizontal = magnitude * math.cos(rad)
    return (x * new_horizontal / horizontal,
            magnitude * math.sin(rad),
            z * new_horizontal / horizontal)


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
            "distance_factor": round(
                victim_distance_factor(
                    sep, victim_max_focus_weight(sep)), 3),
        })
    return {"victim_tracks": len(rows), "kills": rows}



def _yaw_interval_caps(times, kill_times):
    """Per-interval yaw caps in degrees (fix59 A6/A7).

    ``caps[i]`` bounds |yaw[i+1]-yaw[i]|: 25 deg/s generally,
    8 deg/s for intervals whose midpoint is within +-0.25s of
    a kill (camera stillness across the kill moment)."""
    kills = [float(k) for k in (kill_times or ())]
    caps = []
    for i in range(len(times) - 1):
        dt = max(0.0, times[i + 1] - times[i])
        mid = 0.5 * (times[i] + times[i + 1])
        rate = (KILL_STILLNESS_YAW_RATE_MAX_DEG_PER_SEC
                if any(abs(mid - k) <= KILL_STILLNESS_HALF_WINDOW
                       for k in kills)
                else YAW_RATE_MAX_DEG_PER_SEC)
        caps.append(rate * dt)
    return caps


def _limit_angle_steps(values, caps):
    """Slope-limit an angle series to per-interval step caps.

    Average of the greatest cap-Lipschitz minorant and the
    smallest cap-Lipschitz majorant (forward-backward envelope
    passes, same construction as _limit_log_distance).  Both
    envelopes obey every interval cap, so their average does
    too; a sustained over-fast sweep becomes a centred
    cap-rate sweep with reduced total travel, and a single
    jump becomes a ramp spread over neighbouring keys.
    Returns (limited, max_step_deg)."""
    y = [float(v) for v in values]
    if len(y) < 2:
        return y, 0.0
    upper = list(y)   # minorant: only ever moves down
    for i in range(1, len(y)):
        upper[i] = min(upper[i], upper[i - 1] + caps[i - 1])
    for i in range(len(y) - 2, -1, -1):
        upper[i] = min(upper[i], upper[i + 1] + caps[i])
    lower = list(y)   # majorant: only ever moves up
    for i in range(1, len(y)):
        lower[i] = max(lower[i], lower[i - 1] - caps[i - 1])
    for i in range(len(y) - 2, -1, -1):
        lower[i] = max(lower[i], lower[i + 1] - caps[i])
    limited = [0.5 * (a + b) for a, b in zip(upper, lower)]
    max_step = max((abs(limited[i + 1] - limited[i])
                    for i in range(len(limited) - 1)), default=0.0)
    return limited, max_step


def _limit_offset_yaw(times, offsets, kill_times):
    """Cap orbit (offset azimuth) rate by rotating offsets.

    Azimuth is atan2(x, z) of the focus-relative offset; each
    offset is rotated horizontally to the limited azimuth,
    preserving distance and elevation exactly.  Returns
    (offsets, diagnostics) with the measured max yaw rate of
    the limited keys.  Offsets with no horizontal component
    (camera straight overhead) keep their azimuth slot from
    the neighbours and are left unrotated."""
    if len(offsets) < 2:
        return list(offsets), {}
    azimuths = []
    last = 0.0
    for x, _y, z in offsets:
        if math.hypot(x, z) > 1e-9:
            last = math.degrees(math.atan2(x, z))
        azimuths.append(last)
    azimuths = _unwrap_degrees(azimuths)
    caps = _yaw_interval_caps(times, kill_times)
    limited, _max_step = _limit_angle_steps(azimuths, caps)
    out = []
    for (x, y, z), before, after in zip(offsets, azimuths, limited):
        horizontal = math.hypot(x, z)
        if horizontal <= 1e-9 or abs(after - before) <= 1e-12:
            out.append((x, y, z))
            continue
        rad = math.radians(after)
        out.append((horizontal * math.sin(rad), y,
                    horizontal * math.cos(rad)))
    max_rate = 0.0
    for i in range(len(times) - 1):
        dt = times[i + 1] - times[i]
        if dt > 0:
            max_rate = max(max_rate,
                           abs(limited[i + 1] - limited[i]) / dt)
    diag = {
        "yaw_rate_max_deg_per_sec": round(max_rate, 3),
        "yaw_rate_cap_deg_per_sec": YAW_RATE_MAX_DEG_PER_SEC,
        "kill_stillness_yaw_rate_cap_deg_per_sec":
            KILL_STILLNESS_YAW_RATE_MAX_DEG_PER_SEC,
    }
    return out, diag


def framing_required_distance(offset, focus, points, fov_deg):
    """Distance so every point stays in the inner frame.

    Screen-space solve (fix59): project each point (hero /
    victim) relative to the focus onto the camera right/up
    axes implied by ``offset``; with vertical FOV ``fov_deg``
    and 16:9 aspect, |NDC| <= FRAMING_INNER_FRACTION needs
    distance >= (|lateral| + subject radius) /
    (inner * tan(half-FOV)) per axis.  Returns the largest
    required distance over points/axes, or 0 when there is
    nothing to frame.  Depth differences along the view axis
    are ignored (points are near the focus plane), which is
    conservative enough at montage distances."""
    norm = math.sqrt(sum(c * c for c in offset))
    if norm <= 1e-9 or not points:
        return 0.0
    forward = tuple(-c / norm for c in offset)
    # right = forward x world-up; degenerate when looking
    # straight down, then any horizontal axis will do.
    right = (forward[1] * 0.0 - forward[2] * 1.0,
             forward[2] * 0.0 - forward[0] * 0.0,
             forward[0] * 1.0 - forward[1] * 0.0)
    right_norm = math.hypot(right[0], right[2])
    if right_norm <= 1e-9:
        right = (1.0, 0.0, 0.0)
        right_norm = 1.0
    right = (right[0] / right_norm, 0.0, right[2] / right_norm)
    up = (right[1] * forward[2] - right[2] * forward[1],
          right[2] * forward[0] - right[0] * forward[2],
          right[0] * forward[1] - right[1] * forward[0])
    try:
        fov = float(fov_deg)
    except (TypeError, ValueError):
        fov = 60.0
    if not math.isfinite(fov) or fov <= 1.0 or fov >= 179.0:
        fov = 60.0
    tan_v = math.tan(math.radians(fov) / 2.0)
    tan_h = tan_v * FRAME_ASPECT
    required = 0.0
    for point in points:
        rel = tuple(point[a] - focus[a] for a in range(3))
        lateral = abs(sum(rel[a] * right[a] for a in range(3)))
        vertical = abs(sum(rel[a] * up[a] for a in range(3)))
        required = max(
            required,
            (lateral + FRAMING_SUBJECT_RADIUS)
            / (FRAMING_INNER_FRACTION * tan_h),
            (vertical + FRAMING_SUBJECT_RADIUS)
            / (FRAMING_INNER_FRACTION * tan_v))
    return required


def _rate_caps(times, kill_times, normal_rate, stillness_rate):
    """Per-interval caps for a rate that drops near kills."""
    kills = [float(k) for k in (kill_times or ())]
    caps = []
    for i in range(len(times) - 1):
        dt = max(0.0, times[i + 1] - times[i])
        mid = 0.5 * (times[i] + times[i + 1])
        rate = (stillness_rate
                if any(abs(mid - k) <= KILL_STILLNESS_HALF_WINDOW
                       for k in kills)
                else normal_rate)
        caps.append(rate * dt)
    return caps


def _limit_offset_elevation(times, offsets, kill_times,
                            min_elevations=None):
    """Cap offset elevation rate, preserving azimuth/distance.

    Elevation series is slope-limited with the envelope
    average (15 deg/s, 5 deg/s in the stillness window),
    then re-raised to each key's elevation floor so the
    anti-bury guarantee survives limiting.  Returns
    (offsets, diagnostics)."""
    if len(offsets) < 2:
        return list(offsets), {}
    elevations = []
    for x, y, z in offsets:
        elevations.append(math.degrees(
            math.atan2(y, math.hypot(x, z))))
    caps = _rate_caps(times, kill_times,
                      ELEVATION_RATE_MAX_DEG_PER_SEC,
                      KILL_STILLNESS_ELEVATION_RATE_MAX_DEG_PER_SEC)
    limited, _step = _limit_angle_steps(elevations, caps)
    out = []
    for i, (x, y, z) in enumerate(offsets):
        floor = (min_elevations[i]
                 if min_elevations and i < len(min_elevations)
                 else None)
        elev = limited[i]
        if floor:
            elev = max(elev, float(floor))
        if abs(elev - elevations[i]) <= 1e-12:
            out.append((x, y, z))
            continue
        norm = math.sqrt(x * x + y * y + z * z)
        horizontal = math.hypot(x, z)
        if norm <= 1e-9 or horizontal <= 1e-9:
            out.append((x, y, z))
            continue
        rad = math.radians(elev)
        new_horizontal = norm * math.cos(rad)
        out.append((x * new_horizontal / horizontal,
                    norm * math.sin(rad),
                    z * new_horizontal / horizontal))
    max_rate = 0.0
    final = [math.degrees(math.atan2(o[1], math.hypot(o[0], o[2])))
             for o in out]
    for i in range(len(times) - 1):
        dt = times[i + 1] - times[i]
        if dt > 0:
            max_rate = max(max_rate,
                           abs(final[i + 1] - final[i]) / dt)
    return out, {
        "elevation_rate_max_deg_per_sec": round(max_rate, 3),
        "elevation_rate_cap_deg_per_sec":
            ELEVATION_RATE_MAX_DEG_PER_SEC,
    }


def _limit_focus_offsets(times, targets, focus_points, kill_times):
    """Cap look-at (focus-minus-target) offset rate.

    The focus must follow the target, so only the victim
    shift component is limited (600 units/s, 250 in the
    stillness window, componentwise envelope average).
    Returns (focus_points, max_offset_rate)."""
    if len(focus_points) < 2:
        return list(focus_points), 0.0
    caps = _rate_caps(
        times, kill_times,
        LOOK_AT_OFFSET_RATE_MAX_UNITS_PER_SEC,
        KILL_STILLNESS_LOOK_AT_OFFSET_RATE_MAX_UNITS_PER_SEC)
    columns = []
    for axis in range(3):
        values = [focus_points[i][axis] - targets[i][axis]
                  for i in range(len(times))]
        limited, _step = _limit_angle_steps(values, caps)
        columns.append(limited)
    out = [tuple(targets[i][a] + columns[a][i] for a in range(3))
           for i in range(len(times))]
    max_rate = 0.0
    for i in range(len(times) - 1):
        dt = times[i + 1] - times[i]
        if dt > 0:
            delta = math.sqrt(sum(
                (columns[a][i + 1] - columns[a][i]) ** 2
                for a in range(3)))
            max_rate = max(max_rate, delta / dt)
    return out, max_rate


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


def build_sequence_keyframes(samples, plan, start, end,
                             step=KEY_STEP_SECONDS,
                             smooth_sigma=None,
                             preset=None,
                             victim_tracks=None,
                             min_elevation_deg=None,
                             kill_times=None,
                             diagnostics=None,
                             kill_distance_floor=KILL_DISTANCE_FLOOR,
                             narrow_fov_deg=None,
                             distance_scale=1.0) -> dict:
    """対象軌道 + CameraPlan から /replay/sequence 用キーフレーム列を作る。

    ``samples`` は ``[(match_time, target_xyz), ...]`` の対象軌道。
    ``plan`` は ``offset_at(t) -> (x, y, z)`` / ``rotation_at(t) -> dict|None``
    / ``fov_at(t) -> float`` を持つ CameraPlan 互換オブジェクト。
    ``start``..``end``（試合時刻・秒）を ``step`` 刻み（既定 1/30 秒）
    で絶対座標化する。対象位置は等間隔格子＋零位相ガウス平滑化＋
    Catmull-Rom の C1 曲線で評価し（範囲外は端でクランプ）、
    最終的な位置・回転・FOV キーにも弱い零位相平滑化をかけて
    計画側の折れ（キュー窓・シーンキー接合）が速度の段差として
    ゲーム側へ渡らないようにする。回転は +-360 度の巻き戻しを
    解いてから平滑化する（yaw が 179 -> -179 と跳ぶキー列は
    ゲーム側補間で逆回転になる）。``rotation_at`` が None の時刻は
    回転キーフレームを省く（全時刻 None なら cameraRotation は
    空リスト）。blend は両端キーだけ "smoothStep"（ショット境界の
    イーズイン／アウト）、中間キーは "linear"。全キー smoothStep
    だと区間ごとに速度が 0→最大→0 と脈打ち、それ自体がばらつきの
    原因になる（PC診断 2026-12-12: 加速度平均 3.0〜4.1、jump
    6/34、反転率 21%）。playbackSpeed は 1.0 固定（開始・終了の
    2 点、定数なので blend は無関係）。

    ``preset`` は fix41 のカメラ曲線プリセット名
    （CAMERA_CURVE_PRESETS、None は "standard"＝従来パラメータ）。
    平滑化 sigma・距離の寄り／引き・FOV 振幅に反映される。
    ``smooth_sigma`` を明示した場合は対象軌道 sigma だけ
    プリセットより優先する（従来呼び出し互換）。

    サンプル 2 点未満・時刻が単調増加でない・非有限値・
    未知のプリセット名は ValueError。
    """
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
    curve = _TargetCurve(
        samples,
        sigma=(curve_preset["target_sigma"] if smooth_sigma is None
               else smooth_sigma))
    # fix48: [(kill_time, victim_samples), ...] optional.
    victim_curves = []
    for kill_time, track in (victim_tracks or ()):
        victim_curves.append((
            _finite_float(kill_time, "kill_time"),
            _TargetCurve(
                track,
                sigma=(curve_preset["target_sigma"]
                       if smooth_sigma is None else smooth_sigma))))

    count = int(math.floor((end - start) / step + 1e-9))
    key_times = [start + i * step for i in range(count + 1)]
    if end - key_times[-1] > 1e-9:
        key_times.append(end)
    else:
        key_times[-1] = end

    def blend(index, total):
        # Ease only at the shot boundaries; interior keys stay
        # linear so velocity does not pulse every step interval.
        return "smoothStep" if index in (0, total - 1) else "linear"

    focus_points = []
    targets = []
    min_elevations = []
    framing_solve_max_factor = 1.0
    framing_required_max = 0.0
    offsets = []
    plan_rotations = {}         # key_index -> vec3 (plan's own)
    raw_fovs = []
    # fix58: aim rotation at the focus whenever framing was
    # adjusted here (victim / elevation floor / kill push-in).
    aim_at_focus = bool(victim_curves or min_elevation_deg
                        or kill_times)
    dist_end = curve_preset["dist_end"]
    for index, t in enumerate(key_times):
        target = curve.at(t)
        offset = _finite_vec3(plan.offset_at(t), f"offset_at({t})")
        fov = _finite_float(plan.fov_at(t), f"fov_at({t})")
        if distance_scale and float(distance_scale) != 1.0:
            offset = tuple(v * float(distance_scale)
                           for v in offset)
        if narrow_fov_deg and fov > float(narrow_fov_deg):
            # Longer distance, same framing (see constants).
            scale = (math.tan(math.radians(fov) / 2.0)
                     / math.tan(math.radians(
                         float(narrow_fov_deg)) / 2.0))
            offset = tuple(v * scale for v in offset)
            fov = float(narrow_fov_deg)
        if dist_end != 1.0:
            # fix41 preset distance shaping: quintic ease from
            # 1.0 to dist_end, so push-in / pull-back starts
            # and ends with zero added velocity.
            u = (t - start) / (end - start)
            factor = 1.0 + (dist_end - 1.0) * _ease5(u)
            offset = tuple(v * factor for v in offset)
        # fix48 victim framing + foreground-occlusion floor.
        focus = target
        dist_factor = 1.0
        framing_points = [target]
        framing_share = 0.0
        for kill_time, victim_curve in victim_curves:
            victim = victim_curve.at(t)
            separation = math.sqrt(sum(
                (target[a] - victim[a]) ** 2 for a in range(3)))
            # fix59 A4: weight grows with separation.
            weight = victim_focus_weight(t, kill_time, separation)
            if weight <= 0:
                continue
            focus = tuple(focus[a] + weight * (victim[a] - target[a])
                          for a in range(3))
            dist_factor = max(
                dist_factor,
                victim_distance_factor(separation, weight))
            framing_points.append(victim)
            peak = victim_max_focus_weight(separation)
            if peak > 0:
                framing_share = max(framing_share,
                                    min(1.0, weight / peak))
        if dist_factor != 1.0:
            offset = tuple(v * dist_factor for v in offset)
        # fix54: close in only around the kill; raise the
        # occlusion elevation floor there too (explicit
        # low-angle takes pass min_elevation_deg=None and
        # keep their angle, but still get the push-in).
        push_factor, push_weight = kill_distance_factor(
            t, kill_times or ())
        if push_factor != 1.0:
            offset = tuple(v * push_factor for v in offset)
        effective_min_elev = min_elevation_deg
        if min_elevation_deg and push_weight > 0:
            effective_min_elev = (
                min_elevation_deg
                + KILL_OCCLUSION_ELEVATION_BONUS_DEG * push_weight)
        offset = _raise_elevation(offset, effective_min_elev)
        # fix59 framing solve: pull back (capped) so hero and
        # victim both stay inside the inner 80% of frame.
        # This is the spread-based dynamic distance clamp on
        # top of the multiplied distance factors; the
        # composite limiter below still rate-limits the result.
        if len(framing_points) > 1:
            required = framing_required_distance(
                offset, focus, framing_points, fov)
            framing_required_max = max(framing_required_max,
                                       required)
            norm = math.sqrt(sum(c * c for c in offset))
            if norm > 1e-9 and required > norm:
                # Fade the solve in with the focus shift: early
                # in the ramp the victim is allowed near the
                # edge; at the kill both must be inner-frame.
                factor = 1.0 + framing_share * (
                    min(required / norm,
                        FRAMING_SOLVE_MAX_FACTOR) - 1.0)
                framing_solve_max_factor = max(
                    framing_solve_max_factor, factor)
                offset = tuple(v * factor for v in offset)
        targets.append(target)
        min_elevations.append(effective_min_elev)
        focus_points.append(focus)
        offsets.append(offset)
        rotation = plan.rotation_at(t)
        if rotation is not None:
            plan_rotations[index] = _finite_vec3(
                rotation, f"rotation_at({t})")
        raw_fovs.append(fov)

    # fix58 composite limiter: every multiplier above (plan
    # descent/zoom, preset dist_end, victim pullback, kill
    # push-in) is already folded into these offsets; cap the
    # resulting effective-distance log rate and start/kill
    # ratio by scaling offsets radially (direction/elevation
    # unchanged).
    def _norm(v):
        return math.sqrt(sum(c * c for c in v))

    limited, _diag = limit_effective_distances(
        key_times, [_norm(o) for o in offsets], kill_times,
        kill_distance_floor=kill_distance_floor)
    def _rescale(vec, target):
        norm = _norm(vec)
        if norm <= 1e-9 or abs(target - norm) <= 1e-9 * norm:
            return vec
        return tuple(c * (target / norm) for c in vec)

    offsets = [_rescale(o, limited[i])
               for i, o in enumerate(offsets)]
    # fix59: cap look-at offset rate (victim shift component).
    focus_points, look_at_rate = _limit_focus_offsets(
        key_times, targets, focus_points, kill_times)
    raw_positions = [tuple(focus_points[i][a] + offsets[i][a]
                           for a in range(3))
                     for i in range(len(key_times))]

    # Final zero-phase pass over the keys themselves (sigma well
    # under the target smoothing, so kill framing/timing is
    # unchanged; it only rounds plan-side velocity kinks).
    positions_xyz = _smooth_key_channel(
        raw_positions, key_times, curve_preset["position_sigma"])
    # fix58: position smoothing (and focus motion) can re-open
    # a distance-rate violation; re-limit the FINAL effective
    # distances around the focus points so the guarantee holds
    # for the keys actually sent to the game.
    final_offsets = [tuple(positions_xyz[i][a] - focus_points[i][a]
                           for a in range(3))
                     for i in range(len(key_times))]
    limited, distance_diag = limit_effective_distances(
        key_times, [_norm(o) for o in final_offsets], kill_times,
        kill_distance_floor=kill_distance_floor)
    final_offsets = [_rescale(final_offsets[i], limited[i])
                     for i in range(len(key_times))]
    # fix59 A6/A7: cap orbit/yaw rate (25 deg/s, 8 deg/s in the
    # kill stillness window) by rotating the final offsets
    # around their focus points; distance/elevation are
    # preserved exactly, so the limiter guarantees above hold.
    final_offsets, yaw_diag = _limit_offset_yaw(
        key_times, final_offsets, kill_times)
    # fix59: cap elevation rate on the final keys (floor
    # re-raised inside, distance/azimuth preserved).
    # fix59: absolute height floor for normal-height takes,
    # expressed as a per-key elevation floor at the key's
    # distance (distance preserved by the elevation limiter).
    height_min_elevations = []
    for i, off in enumerate(final_offsets):
        floor_elev = min_elevations[i]
        if min_elevation_deg:
            norm = math.sqrt(sum(c * c for c in off))
            if norm > MIN_CAM_HEIGHT_ABS:
                height_elev = math.degrees(math.asin(
                    MIN_CAM_HEIGHT_ABS / norm))
                floor_elev = max(floor_elev or 0.0, height_elev)
        height_min_elevations.append(floor_elev)
    final_offsets, elevation_diag = _limit_offset_elevation(
        key_times, final_offsets, kill_times,
        min_elevations=height_min_elevations)
    elevation_diag["min_cam_height_abs"] = (
        MIN_CAM_HEIGHT_ABS if min_elevation_deg else None)
    elevation_diag["min_offset_height"] = round(
        min((o[1] for o in final_offsets), default=0.0), 1)
    positions_xyz = [
        tuple(focus_points[i][a] + final_offsets[i][a]
              for a in range(3))
        for i in range(len(key_times))]
    if diagnostics is not None:
        diagnostics.update(distance_diag)
        diagnostics.update(yaw_diag)
        diagnostics.update(elevation_diag)
        diagnostics.update({
            "framing_solve_max_factor": round(
                framing_solve_max_factor, 4),
            "framing_required_distance_max": round(
                framing_required_max, 1),
            "framing_inner_fraction": FRAMING_INNER_FRACTION,
            "look_at_offset_rate_max_units_per_sec": round(
                look_at_rate, 1),
            "focus_height_offset": FOCUS_HEIGHT_OFFSET,
        })
        # Occupancy / centre-offset estimates at the kill key
        # (diagnostics only; see constants for the trade-off).
        kill_key = min(
            range(len(key_times)),
            key=lambda i: abs(key_times[i] - kill_times[0])) \
            if kill_times else len(key_times) // 2
        kill_dist = math.sqrt(sum(
            c * c for c in final_offsets[kill_key]))
        kill_fov = raw_fovs[kill_key] if raw_fovs else 60.0
        if kill_dist > 1e-9 and 1.0 < kill_fov < 179.0:
            tan_v = math.tan(math.radians(kill_fov) / 2.0)
            diagnostics["subject_occupancy_estimate"] = round(
                SUBJECT_HEIGHT_UNITS
                / (2.0 * kill_dist * tan_v), 4)
            diagnostics["occupancy_target_normal"] = list(
                OCCUPANCY_TARGET_NORMAL)
            diagnostics["occupancy_target_kill"] = list(
                OCCUPANCY_TARGET_KILL)
            rel = tuple(targets[kill_key][a]
                        - focus_points[kill_key][a]
                        for a in range(3))
            diagnostics["center_offset_estimate"] = round(
                math.sqrt(sum(c * c for c in rel))
                / (2.0 * kill_dist * tan_v * FRAME_ASPECT), 4)
            diagnostics["center_offset_target_max"] = (
                CENTER_OFFSET_TARGET_MAX)
    # fix58: rotation recomputed AFTER position smoothing /
    # limiting, from the smoothed position toward the focus
    # point, so facing matches the keys actually sent (the
    # plan rotation was computed from pre-limit offsets).
    raw_rotations = []
    rotation_recompute_fallbacks = 0
    for index in sorted(plan_rotations):
        rotation = plan_rotations[index]
        if aim_at_focus:
            try:
                from core.camera_tuning import target_center_rotation
                # fix59: aim at chest height, not the ground.
                aim = (focus_points[index][0],
                       focus_points[index][1]
                       + FOCUS_HEIGHT_OFFSET,
                       focus_points[index][2])
                off = tuple(positions_xyz[index][a] - aim[a]
                            for a in range(3))
                rot = target_center_rotation(off)
                rotation = (rot["x"], rot["y"], rot["z"]) \
                    if isinstance(rot, dict) else rot
            except Exception:
                # Stale plan rotation would be sent; count it
                # in diagnostics instead of hiding it.
                rotation_recompute_fallbacks += 1
        raw_rotations.append((index, rotation))
    # fix40 (lolnam lolnamFov idea): FOV gets its own, gentler
    # interpolation than position/rotation -- stronger zero-phase
    # smoothing plus smoothStep on every key, so a push-in eases
    # continuously instead of following the dense linear keys.
    # FOV range is small, so the per-interval easing that would
    # pulse camera velocity only softens the zoom.
    # fix41: the preset scales the FOV swing around its mean
    # (push_in amplifies, linger/smooth damp) before smoothing.
    fov_gain = curve_preset["fov_gain"]
    if fov_gain != 1.0 and raw_fovs:
        mean_fov = sum(raw_fovs) / len(raw_fovs)
        raw_fovs = [mean_fov + (v - mean_fov) * fov_gain
                    for v in raw_fovs]
    fov_rows = _smooth_key_channel(
        [(v, 0.0, 0.0) for v in raw_fovs], key_times,
        curve_preset["fov_sigma"])
    if narrow_fov_deg:
        cap = float(narrow_fov_deg)
        fov_rows = [(min(row[0], cap), row[1], row[2])
                    for row in fov_rows]
    rotation_xyz = {}
    if raw_rotations:
        rot_times = [key_times[i] for i, _v in raw_rotations]
        columns = [_unwrap_degrees([v[a] for _i, v in raw_rotations])
                   for a in range(3)]
        rows = [tuple(columns[a][k] for a in range(3))
                for k in range(len(raw_rotations))]
        rows = _smooth_key_channel(
            rows, rot_times, curve_preset["rotation_sigma"])
        # fix59 A6/A7: rotation yaw (x = azimuth in the replay
        # Euler convention) gets the same rate caps as the
        # offset orbit, for plans whose rotation is not
        # recomputed from the (already capped) offsets.
        yaw_column, _step = _limit_angle_steps(
            [row[0] for row in rows],
            _yaw_interval_caps(rot_times, kill_times))
        elev_column, _step = _limit_angle_steps(
            [row[1] for row in rows],
            _rate_caps(rot_times, kill_times,
                       ELEVATION_RATE_MAX_DEG_PER_SEC,
                       KILL_STILLNESS_ELEVATION_RATE_MAX_DEG_PER_SEC))
        rows = [(yaw_column[k], elev_column[k], rows[k][2])
                for k in range(len(rows))]
        rotation_xyz = {raw_rotations[k][0]: rows[k]
                        for k in range(len(rows))}

    if diagnostics is not None:
        diagnostics["rotation_recompute_fallbacks"] = (
            rotation_recompute_fallbacks)
        # Self-check: angle between each rotation key's
        # forward vector and the direction to the chest-height
        # aim point; a large value means stale/misaimed keys.
        max_aim_error = 0.0
        for index, xyz in rotation_xyz.items():
            yaw = math.radians(xyz[0])
            pitch = math.radians(xyz[1])
            forward = (math.sin(yaw) * math.cos(pitch),
                       -math.sin(pitch),
                       math.cos(yaw) * math.cos(pitch))
            aim = (focus_points[index][0],
                   focus_points[index][1] + FOCUS_HEIGHT_OFFSET,
                   focus_points[index][2])
            to_aim = tuple(aim[a] - positions_xyz[index][a]
                           for a in range(3))
            norm = math.sqrt(sum(c * c for c in to_aim))
            if norm > 1e-9:
                cosang = max(-1.0, min(1.0, sum(
                    forward[a] * to_aim[a] for a in range(3))
                    / norm))
                max_aim_error = max(
                    max_aim_error,
                    math.degrees(math.acos(cosang)))
        diagnostics["rotation_aim_error_max_deg"] = round(
            max_aim_error, 3)
    positions = [{
        "time": round(t, 6),
        "value": {"x": xyz[0], "y": xyz[1], "z": xyz[2]},
        "blend": blend(index, len(key_times)),
    } for index, (t, xyz) in enumerate(zip(key_times, positions_xyz))]
    rotations = [{
        "time": round(key_times[index], 6),
        "value": {"x": xyz[0], "y": xyz[1], "z": xyz[2]},
        "blend": blend(pos, len(raw_rotations)),
    } for pos, (index, xyz) in enumerate(sorted(rotation_xyz.items()))]
    fovs = [{
        "time": round(t, 6),
        "value": row[0],
        "blend": "smoothStep",
    } for t, row in zip(key_times, fov_rows)]

    return {
        "cameraPosition": positions,
        "cameraRotation": rotations,
        "fieldOfView": fovs,
        "playbackSpeed": [
            {"time": round(start, 6), "value": 1.0, "blend": "smoothStep"},
            {"time": round(end, 6), "value": 1.0, "blend": "smoothStep"},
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
        dist_scale=float(getattr(template, "dist_scale", 0.8)),
        rig=RigInfo(mode="fps", third=True, h=_rig_horizontal(initial_offset)),
        # fix59: missing third_elev defaults to the 40deg
        # anti-bury floor (was 28, below the floor); an
        # explicit template value (incl. low-angle takes) is
        # preserved and the sequence floor still applies to
        # normal-height takes in build_sequence_keyframes.
        third_elev=float(getattr(template, "third_elev", None)
                         or MIN_ELEVATION_DEG),
        third_dist=float(getattr(template, "third_dist", 950.0)),
        third_yaw=float(getattr(template, "third_yaw", 0.0) or 0.0),
        motion_arc=float(getattr(template, "motion_arc", 0.0)),
        motion_dolly=float(getattr(template, "motion_dolly", 0.0)),
        motion_profile=getattr(template, "motion_profile", "cinematic"),
        scene_keyframes=tuple(getattr(template, "scene_keyframes", None) or ()),
        smart_composition=bool(getattr(template, "smart_composition", False)),
        team=getattr(player, "team", None) or "ORDER",
    )
    plan.camera_control_mode = "fixed_auto"
    # fix58: sequence-only FOV bonus +2 (was +8 via core
    # FIXED_AUTO_FOV_BONUS; conventional path keeps +8).
    plan.fov_bonus = SEQUENCE_FOV_BONUS
    directional = {key: getattr(template, key, None) for key in
                   ("yaw_sweep", "elev_start", "elev_end",
                    "dist_start", "dist_end")}
    if any(value is not None for value in directional.values()):
        return DirectionalPlan(plan, start, end, **directional)
    return plan


class SequenceApiProxy:
    """実 api を包み、再生中のカメラ姿勢 set_render だけを落とすプロキシ。

    撮影本体（core/jobs.py）が内部で CameraDirector を作り set_render で
    姿勢を送り続けるため、sequence 補間と競合しないよう、再生中
    （set_playback(paused=False) 〜 set_playback(paused=True)）に来た
    set_render のうちカメラ姿勢キー（selectionOffset / cameraRotation /
    cameraAttached / cameraMode / selectionName / fieldOfView）だけを
    落とす。残り（HUD 等）があれば委譲し、無ければ何も送らない。
    再生前・一時停止後の set_render はそのまま委譲する（初期姿勢や
    HUD 設定を通すため）。

    ``sequence`` を渡すと送信タイミングもプロキシが管理する。
    PC 実測（2026-12-12）では、撮影前に sequence を POST しておくと
    撮影本体の基準座標取得（top/fps の読み戻し）が sequence に
    固定されたカメラを読んでしまい、対象/モード不一致で手動カメラへ
    フォールバックして撮影が成立しなかった。そこで sequence は
    撮影本体が再生中に最初の姿勢書込みを送ってきた時点（＝基準取得が
    終わり Director が動き出した時点）で初めて POST し、一時停止で
    解除する。再開時は再生開始前に再 POST する。一時停止中の
    render 読み戻し・姿勢書込みでも念のため解除してから委譲する。

    ``suppressed_writes`` は姿勢キーを 1 つ以上落とした set_render
    呼び出しの回数（1 呼び出し = 1 回。キー数ではない）。
    ``sequence_posts`` は sequence を POST した回数。
    playback / render / playerlist / events / seek / post / get / close
    等、その他の属性アクセスは実 api へ委譲する。post("/replay/sequence",
    ...) も委譲するので、中央はプロキシ経由で解除できる。
    """

    _OWN_ATTRS = frozenset({
        "_api", "_playing", "suppressed_writes",
        "_sequence", "_sequence_active", "_sequence_armed",
        "sequence_posts",
    })

    def __init__(self, api, sequence=None):
        object.__setattr__(self, "_api", api)
        object.__setattr__(self, "_playing", False)
        object.__setattr__(self, "suppressed_writes", 0)
        object.__setattr__(self, "_sequence", sequence)
        object.__setattr__(self, "_sequence_active", False)
        object.__setattr__(self, "_sequence_armed", False)
        object.__setattr__(self, "sequence_posts", 0)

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

    def _post_sequence(self):
        sequence = object.__getattribute__(self, "_sequence")
        if sequence is None or self.sequence_active:
            return
        self.api.post("/replay/sequence", sequence)
        object.__setattr__(self, "_sequence_active", True)
        object.__setattr__(self, "_sequence_armed", True)
        object.__setattr__(
            self, "sequence_posts", self.sequence_posts + 1)

    def _clear_sequence(self):
        if not self.sequence_active:
            return
        # Mark inactive first: a failed clear must not wedge the
        # proxy into retrying on every paused read.
        object.__setattr__(self, "_sequence_active", False)
        self.api.post("/replay/sequence", {})

    def __getattr__(self, name):
        # 通常の属性探索で見つからなかったものだけがここに来る。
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
        if kw.get("paused") is False \
                and object.__getattribute__(self, "_sequence_armed"):
            # Resume after a pause cleared the sequence: re-post
            # before playback restarts so interpolation owns the
            # camera from the first resumed frame.
            self._post_sequence()
        result = self.api.set_playback(**kw)
        if kw.get("paused") is False:
            object.__setattr__(self, "_playing", True)
        elif kw.get("paused") is True:
            object.__setattr__(self, "_playing", False)
            # Baseline reads happen while paused; a live sequence
            # would pin the camera they read back (PC 2026-12-12).
            try:
                self._clear_sequence()
            except Exception:
                pass
        return result

    def render(self):
        if not self.playing and self.sequence_active:
            try:
                self._clear_sequence()
            except Exception:
                pass
        return self.api.render()

    def set_render(self, **kw):
        if not self.playing:
            if self.sequence_active and POSE_RENDER_KEYS & kw.keys():
                try:
                    self._clear_sequence()
                except Exception:
                    pass
            return self.api.set_render(**kw)
        kept = {k: v for k, v in kw.items() if k not in POSE_RENDER_KEYS}
        if len(kept) != len(kw):
            # First director pose write while playing: baseline
            # acquisition is done, so the sequence may take over
            # now.  A failed POST propagates and the caller falls
            # back to conventional filming.
            self._post_sequence()
            object.__setattr__(
                self, "suppressed_writes", self.suppressed_writes + 1)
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


def post_sequence(api, sequence):
    """キーフレーム列を /replay/sequence へ POST する。例外は伝播。"""
    return api.post("/replay/sequence", sequence)


def clear_sequence(api):
    """空オブジェクトの POST で sequence を解除する。例外は伝播。"""
    return api.post("/replay/sequence", {})
