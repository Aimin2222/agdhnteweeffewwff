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
    "DirectionalPlan",
    "SequenceApiProxy",
    "build_sequence_keyframes",
    "clear_sequence",
    "make_camera_plan",
    "post_sequence",
    "sample_target_trajectory",
    "sequence_enabled",
    "smooth_trajectory",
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


def smooth_trajectory(samples, radius=2) -> list:
    """対象軌道の中心移動平均（ばらつき対策、2026-12-12）。

    サンプリングはポーリング時刻のジッタと render 値の量子化を
    そのまま含むため、生の軌道を絶対座標キーにするとカメラ位置
    がサンプルごとに跳ねる。中心対称の三角重み [1,2,3,2,1] で
    平滑化する（中心対称なので遅れは出ず、等速直線運動は不変。
    端は反射で延長して端点も直線運動では不変）。急なダッシュは
    数サンプル分だけ角が丸くなるが、カメラが対象から外れる量は
    その丸みの範囲に収まる。"""
    rows = _validate_samples(samples)
    if radius < 1 or len(rows) < 3:
        return rows
    weights = [radius + 1 - abs(i) for i in range(-radius, radius + 1)]
    total = float(sum(weights))
    n = len(rows)

    def reflected(index):
        # Point-reflect through the end samples (not mirror the
        # values) so linear motion stays exact at the ends too.
        if index < 0:
            end, inner = rows[0][1], reflected(-index)
            return tuple(2.0 * a - b for a, b in zip(end, inner))
        if index >= n:
            end, inner = rows[-1][1], reflected(2 * (n - 1) - index)
            return tuple(2.0 * a - b for a, b in zip(end, inner))
        return rows[index][1]

    out = []
    for i, (t, _xyz) in enumerate(rows):
        acc = [0.0, 0.0, 0.0]
        for offset, weight in zip(range(-radius, radius + 1), weights):
            xyz = reflected(i + offset)
            for axis in range(3):
                acc[axis] += weight * xyz[axis]
        out.append((t, tuple(v / total for v in acc)))
    return out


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


def build_sequence_keyframes(samples, plan, start, end, step=0.1) -> dict:
    """対象軌道 + CameraPlan から /replay/sequence 用キーフレーム列を作る。

    ``samples`` は ``[(match_time, target_xyz), ...]`` の対象軌道。
    ``plan`` は ``offset_at(t) -> (x, y, z)`` / ``rotation_at(t) -> dict|None``
    / ``fov_at(t) -> float`` を持つ CameraPlan 互換オブジェクト。
    ``start``..``end``（試合時刻・秒）を ``step`` 刻みで絶対座標化する。
    対象位置はサンプル間を線形補間し、範囲外は端でクランプする。
    ``rotation_at`` が None の時刻は回転キーフレームを省く（全時刻 None
    なら cameraRotation は空リスト）。対象軌道は smooth_trajectory で
    平滑化してから絶対座標化する。blend は両端キーだけ "smoothStep"
    （ショット境界のイーズイン／アウト）、中間キーは "linear"。
    全キー smoothStep だと 0.1 秒区間ごとに速度が 0→最大→0 と
    脈打ち、それ自体がばらつきの原因になる（PC診断 2026-12-12:
    加速度平均 3.0〜4.1、jump 6/34）。playbackSpeed は 1.0 固定
    （開始・終了の 2 点、定数なので blend は無関係）。

    サンプル 2 点未満・時刻が単調増加でない・非有限値は ValueError。
    """
    start = _finite_float(start, "start")
    end = _finite_float(end, "end")
    step = _finite_float(step, "step")
    if end <= start:
        raise ValueError(f"end は start より後である必要があります: {start}..{end}")
    if step <= 0:
        raise ValueError(f"step は正の値である必要があります: {step}")
    rows = smooth_trajectory(samples)
    times = [row[0] for row in rows]

    count = int(math.floor((end - start) / step + 1e-9))
    key_times = [start + i * step for i in range(count + 1)]
    if end - key_times[-1] > 1e-9:
        key_times.append(end)
    else:
        key_times[-1] = end

    def blend(index):
        # Ease only at the shot boundaries; interior keys stay
        # linear so velocity does not pulse every step interval.
        return "smoothStep" if index in (0, len(key_times) - 1) \
            else "linear"

    positions = []
    rotations = []
    fovs = []
    for index, t in enumerate(key_times):
        target = _target_at(rows, times, t)
        offset = _finite_vec3(plan.offset_at(t), f"offset_at({t})")
        positions.append({
            "time": round(t, 6),
            "value": {
                "x": target[0] + offset[0],
                "y": target[1] + offset[1],
                "z": target[2] + offset[2],
            },
            "blend": blend(index),
        })
        rotation = plan.rotation_at(t)
        if rotation is not None:
            rot = _finite_vec3(rotation, f"rotation_at({t})")
            rotations.append({
                "time": round(t, 6),
                "value": {"x": rot[0], "y": rot[1], "z": rot[2]},
                "blend": blend(index),
            })
        fovs.append({
            "time": round(t, 6),
            "value": _finite_float(plan.fov_at(t), f"fov_at({t})"),
            "blend": blend(index),
        })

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
                             poll_interval=0.05, timeout_margin=30.0) -> list:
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
    return samples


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
        third_elev=float(getattr(template, "third_elev", 28.0)),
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
