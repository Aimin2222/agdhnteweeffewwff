"""Game-side recording (/replay/recording) -- primary filming (fix51).

fix41 investigation (lolnam recording schema + LeagueDirector):
the Replay API can record inside the game engine with
``enforceFrameRate`` (frame-stepped output, no dropped frames
from capture load), codec webm/png, start/end times and a
replay speed.  That is how lolnam/LeagueDirector export.

fix51 (Aimin 2026-12-13: lolnam方式でやろう): this is now the
primary filming path, wired into live_capture per take:

* sequence keyframes (identical camera work) are POSTed, then
  /replay/recording records the shot window frame-stepped;
* the produced webm must pass probe_game_recording()
  (resolution / duration / frame count / fps measured with
  ffprobe) and convert to the renderer's h264 MP4 shape --
  only a measured pass is accepted, never a guessed one;
* audio does not exist game-side, so the take WAV is the
  dor.gg recording audio extracted at the sync position, or
  silence when that is unavailable (recorded either way);
* event-sync offsets are planned zeros (frame-stepped from
  startTime by construction) and marked unverified;
* ANY failure (start, wait/timeout, probe, convert) falls
  back to the conventional screen-capture take for that shot
  only, with the reason in the log and diagnostics;
* previous recording state and the sequence are always
  restored/cleared.

Still unverified on the real machine: webm path semantics,
the completion signal shape, whether POST blocks, and exact
event alignment.  MONTAGE_GAME_RECORDING=0 disables the
primary path and restores conventional-only filming.

fix64 (flicker root-cause): a take whose measured
``duration_ratio`` is outside 1.0 +/- 2% (real-machine takes
measured 4.0-4.5x) is DISCARDED, never retime-compressed
into shape -- compressing a 4x-stretched take was shipping
the flicker.  probe_game_recording() raises, the caller
falls back to conventional filming for that shot, and the
circuit breaker opens after ONE such failure because the
ratio abnormality is deterministic for the session, not a
per-take accident.  Retime survives only as a small
correction when the ratio is already within +/-2% (and the
frame count is within +/-2%).
"""
from __future__ import annotations

import math
import os
import time

__all__ = [
    "DUPLICATE_TARGET_RATIO",
    "DURATION_RATIO_TOLERANCE",
    "DETERMINISTIC_FAILURE_CATEGORIES",
    "duration_ratio_within_tolerance",
    "duration_ratio_diagnosis",
    "RECORDING_METHOD",
    "RECORDING_VARIANTS",
    "RecordingVariantSelector",
    "probe_verdict",
    "variant_experiment",
    "recording_experiment",
    "playback_slope",
    "frame_interval_stats",
    "RECORDING_DIAGNOSTIC_CONDITIONS",
    "run_recording_diagnostics",
    "GAME_RECORDING_BLOCKERS_JA",
    "GameRecordingSession",
    "GameRecordingCircuitBreaker",
    "GameRecordingProbeError",
    "adapt_game_recording_take",
    "build_recording_request",
    "classify_game_recording_failure",
    "game_recording_enabled",
    "preserve_failed_webm",
    "probe_game_recording",
    "plan_game_recording_takes",
    "convert_args",
    "GameRecordingError",
    "record_game_take",
    "retime_eligible",
    "score_game_recording_take",
    "normalize_recording_path",
    "convert_game_recording",
    "CONVERT_NVENC_CQ",
    "parse_freezedetect",
]

_ENV_VAR = "MONTAGE_GAME_RECORDING"
_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})

#: Why the existing filming cannot simply switch to this yet.
GAME_RECORDING_BLOCKERS_JA = (
    "ゲーム側録画（/replay/recording、enforceFrameRate）は"
    "fix51で撮影の本命になりました（lolnam方式）。"
    "失敗したテイクは従来の画面キャプチャ撮影へ自動で"
    "フォールバックします。長さの比（duration_ratio）が"
    "1.00±0.02倍の外のテイクは、retimeで圧縮して使わず"
    "破棄して従来方式へ切り替えます（fix64、実測4.0〜"
    "4.5倍の圧縮がチラつきの原因でした）。音声はゲーム側"
    "録画では取れないため、dor.gg録画の音声を同期位置から"
    "切り出して使い、"
    "取れない場合は無音WAVで補います（記録に明示）。"
    "出力形式（webmのパス意味論・完了通知の形）は実機未検証"
    "です。probeで実測できたテイクだけを合格とし、"
    "推測では合格にしません。無効化は環境変数 "
    "MONTAGE_GAME_RECORDING=0。"
)

_CODECS = frozenset({"webm", "png"})

#: fix66 recording method name, recorded in every diagnostic
#: (never in the POST body).  The request procedure is
#: replaceable as one unit: build_recording_request() builds
#: the body and GameRecordingSession.start() performs the
#: official LeagueDirector sequence (playback.play() first,
#: then POST /replay/recording).  Bump this name whenever
#: the procedure changes so PC logs prove which method ran.
RECORDING_METHOD = "leaguedirector_official_v3_variant_trial"


def recording_experiment(env=None) -> dict:
    """One-variable recording experiment config (fix66 P0).

    Defaults are the official procedure with
    enforceFrameRate=false (fix67): the 2026-12-15 PC
    diagnostic (6s window) measured playback slope 0.731
    with enforce=true, 0.729 with +replaySpeed (speed
    irrelevant), 1.019 with enforce=false (normal), and
    0.390 at fps=144/enforce=true -- enforce=true paces in
    real time and stretches the take.  Native-rate VFR is
    resampled to CFR60 by PTS downstream.
    Environment variables flip exactly one variable at a
    time for the experiment log (discussion-2357):
    MONTAGE_RECORDING_FPS=144|240,
    MONTAGE_RECORDING_ENFORCE_FRAME_RATE=0,
    MONTAGE_RECORDING_SEND_REPLAY_SPEED=1.0 (+replaySpeed),
    MONTAGE_RECORDING_NO_PLAY=1 (-play).  Invalid values
    fall back to the baseline, never to a guess.  The label
    is recorded in diagnostics so experiment takes are
    distinguishable from baseline takes."""
    source = os.environ if env is None else env
    fps, enforce, send_speed, play = 60.0, False, None, True
    lossless = True
    # fix68 variant axes: omit framesPerSecond entirely
    # (MONTAGE_RECORDING_NO_FPS=1) and/or lossless=false
    # (MONTAGE_RECORDING_LOSSLESS=0).  The 2026-12-15 09:22
    # PC take (enforce=false, fps=60 sent, lossless=true)
    # measured 3.30s/41 frames for a 2.52s request =
    # 12.4 effective fps: duration improved but the
    # lossless VP9 encode load starves rendering.
    if str(source.get("MONTAGE_RECORDING_NO_FPS") or "") \
            .strip().lower() in ("1", "true", "on", "yes"):
        fps = None
    raw_lossless = source.get("MONTAGE_RECORDING_LOSSLESS")
    if raw_lossless is not None and str(raw_lossless).strip() \
            .lower() in ("0", "false", "off", "no"):
        lossless = False
    raw_fps = source.get("MONTAGE_RECORDING_FPS")
    if raw_fps:
        try:
            value = float(raw_fps)
            if math.isfinite(value) and 1 <= value <= 240:
                fps = value
        except (TypeError, ValueError):
            pass
    raw_enforce = source.get(
        "MONTAGE_RECORDING_ENFORCE_FRAME_RATE")
    if raw_enforce is not None and str(raw_enforce).strip() \
            .lower() in ("1", "true", "on", "yes"):
        enforce = True
    raw_speed = source.get("MONTAGE_RECORDING_SEND_REPLAY_SPEED")
    if raw_speed:
        try:
            value = float(raw_speed)
            if math.isfinite(value) and 0.05 <= value <= 8.0:
                send_speed = value
        except (TypeError, ValueError):
            pass
    if str(source.get("MONTAGE_RECORDING_NO_PLAY") or "") \
            .strip().lower() in ("1", "true", "on", "yes"):
        play = False
    changes = []
    if fps is None:
        changes.append("no-framesPerSecond")
    elif fps != 60.0:
        changes.append(f"fps={fps:g}")
    if not lossless:
        changes.append("lossless=false")
    if enforce:
        changes.append("enforceFrameRate=true")
    if send_speed is not None:
        changes.append(f"+replaySpeed={send_speed:g}")
    if not play:
        changes.append("-play")
    return {
        "fps": fps, "enforce_frame_rate": enforce,
        "lossless": lossless,
        "send_replay_speed": send_speed,
        "play_before_recording": play,
        "label": ("official_baseline" if not changes
                  else "experiment:" + ",".join(changes)),
    }


#: fix68 production variant trial.  One failed variant no
#: longer abandons game-side recording for the session:
#: variants are tried in order on the same shot, the first
#: probe-passing one is adopted for the session, and a
#: >=50 effective-fps pass is preferred over a 30-50 pass
#: (remaining variants still get tried for a better take).
MIN_EFFECTIVE_FPS = 30.0
PREFERRED_EFFECTIVE_FPS = 50.0

RECORDING_VARIANTS = (
    {"name": "variant_a_no_fps_lossless_off",
     "label": "A:no-framesPerSecond+enforce=false+lossless=false",
     "fps": None, "enforce_frame_rate": False,
     "lossless": False},
    {"name": "variant_b_fps60_lossless_off",
     "label": "B:fps60+enforce=false+lossless=false",
     "fps": 60.0, "enforce_frame_rate": False,
     "lossless": False},
    {"name": "variant_c_current_lossless_on",
     "label": "C:fps60+enforce=false+lossless=true(current)",
     "fps": 60.0, "enforce_frame_rate": False,
     "lossless": True},
)


def variant_experiment(variant) -> dict:
    """Experiment-shaped config dict for one variant."""
    return {"fps": variant.get("fps"),
            "enforce_frame_rate": bool(
                variant.get("enforce_frame_rate", False)),
            "lossless": bool(variant.get("lossless", True)),
            "send_replay_speed": None,
            "play_before_recording": True,
            "variant": variant.get("name"),
            "label": variant.get("label")
                     or variant.get("name")}


def probe_verdict(evidence) -> dict:
    """Pass/preferred verdict from probe evidence (pure).

    Pass = duration_ratio within 1.0 +/- 2% AND effective
    fps >= 30.  Preferred = pass with effective fps >= 50.
    Missing measurements never pass."""
    ev = evidence if isinstance(evidence, dict) else {}
    try:
        eff = float(ev.get("effective_fps"))
    except (TypeError, ValueError):
        eff = None
    ratio = ev.get("duration_ratio")
    passed = bool(
        eff is not None and math.isfinite(eff)
        and eff >= MIN_EFFECTIVE_FPS
        and duration_ratio_within_tolerance(ratio))
    return {"passed": passed,
            "preferred": bool(
                passed and eff >= PREFERRED_EFFECTIVE_FPS),
            "effective_fps": eff,
            "duration_ratio": ratio}


class RecordingVariantSelector:
    """Session state for the fix68 variant trial.

    ``variants_to_try`` order: adopted variant first (then
    the rest as same-shot fallback if it regresses), else
    A -> B -> C.  The caller stops early on a preferred
    (>=50fps) pass during initial selection, otherwise
    tries every variant and adopts the best passing one.
    ``exhausted`` (all tried, none passing) is the only
    state that gives up game-side recording."""

    def __init__(self, variants=None):
        self.variants = [dict(v) for v in
                         (variants or RECORDING_VARIANTS)]
        self.adopted = None
        self.best_passing = None  # (name, effective_fps)
        self.exhausted = False
        self.trials = []

    def variants_to_try(self):
        if self.exhausted:
            return []
        if self.adopted:
            head = [v for v in self.variants
                    if v["name"] == self.adopted]
            return head + [v for v in self.variants
                           if v["name"] != self.adopted]
        return list(self.variants)

    def record_trial(self, variant, *, evidence=None,
                     error=None):
        verdict = probe_verdict(evidence)
        trial = {"variant": variant.get("name"),
                 "label": variant.get("label"),
                 "passed": verdict["passed"],
                 "preferred": verdict["preferred"],
                 "effective_fps": verdict["effective_fps"],
                 "duration_ratio": verdict["duration_ratio"],
                 "error": (str(error) if error else None)}
        self.trials.append(trial)
        if verdict["passed"]:
            eff = verdict["effective_fps"]
            if self.best_passing is None \
                    or eff > self.best_passing[1]:
                self.best_passing = (variant["name"], eff)
            if verdict["preferred"]:
                self.adopted = variant["name"]
                self.exhausted = False
        return trial

    def adopt(self, name):
        self.adopted = name
        self.exhausted = False

    def adopt_best(self):
        if self.best_passing:
            self.adopt(self.best_passing[0])
        return self.adopted

    def mark_exhausted(self):
        if not self.best_passing:
            self.exhausted = True
        return self.exhausted

    @property
    def diagnostics(self):
        return {"adopted_variant": self.adopted,
                "best_passing": (
                    {"variant": self.best_passing[0],
                     "effective_fps": self.best_passing[1]}
                    if self.best_passing else None),
                "exhausted": self.exhausted,
                "trials": list(self.trials),
                "min_effective_fps": MIN_EFFECTIVE_FPS,
                "preferred_effective_fps":
                    PREFERRED_EFFECTIVE_FPS}


def playback_slope(samples) -> dict:
    """P0: playback.time slope vs wall clock (pure).

    ``samples`` is [(wall_seconds, playback_time), ...]
    taken while recording.  Slope ~1.0 means the replay
    advanced in real time; ~0.2 would prove the 5x stretch
    happens during recording (engine stepping slowly),
    while slope ~1 with a 5x file duration points at
    timestamps/container instead."""
    pts = [(float(w), float(t)) for w, t in (samples or [])
           if math.isfinite(float(w)) and math.isfinite(float(t))]
    if len(pts) < 2 or pts[-1][0] <= pts[0][0]:
        return {"samples": len(pts), "slope": None}
    wall = pts[-1][0] - pts[0][0]
    game = pts[-1][1] - pts[0][1]
    return {"samples": len(pts),
            "wall_seconds": round(wall, 3),
            "playback_seconds": round(game, 3),
            "slope": round(game / wall, 4) if wall else None,
            "first_playback_time": pts[0][1],
            "last_playback_time": pts[-1][1]}


def frame_interval_stats(pts_times, fps=60) -> dict:
    """P0: frame-interval distribution from packet PTS (pure)."""
    pts = sorted(float(t) for t in (pts_times or [])
                 if math.isfinite(float(t)))
    if len(pts) < 2:
        return {"frames": len(pts), "intervals": 0}
    intervals = [b - a for a, b in zip(pts, pts[1:])]
    ordered = sorted(intervals)
    def pct(q):
        return ordered[min(len(ordered) - 1,
                           int(q * len(ordered)))]
    nominal = 1.0 / fps if fps else 1.0 / 60.0
    return {
        "frames": len(pts), "intervals": len(intervals),
        "interval_ms_mean": round(
            1000 * sum(intervals) / len(intervals), 3),
        "interval_ms_median": round(1000 * pct(0.5), 3),
        "interval_ms_p95": round(1000 * pct(0.95), 3),
        "interval_ms_max": round(1000 * ordered[-1], 3),
        "near_zero_intervals": sum(
            1 for v in intervals if v <= 0.001),
        "gap_intervals_over_1p5x_nominal": sum(
            1 for v in intervals if v > 1.5 * nominal),
        "nominal_interval_ms": round(1000 * nominal, 3),
    }

#: fix56 quality target (Claude 10/10 proposal): a game-side
#: take should measure duplicate frames below 0.5%.  Recorded
#: in QA/diagnostics as a target + within-target flag; it is
#: not (yet) a hard rejection gate on its own.
DUPLICATE_TARGET_RATIO = 0.005

#: fix64: the ONLY duration ratio a game-side take may ship
#: with.  Outside 1.0 +/- this, the take is discarded and
#: conventional filming takes over; retime is a small
#: correction inside the band, never a 4x compression.
DURATION_RATIO_TOLERANCE = 0.02

#: Failure categories that are deterministic for the whole
#: session, so the circuit breaker opens on the FIRST one
#: instead of wasting two more takes proving it (fix64).
DETERMINISTIC_FAILURE_CATEGORIES = frozenset(
    {"duration_ratio_mismatch"})


def duration_ratio_within_tolerance(ratio) -> bool:
    """True when ``ratio`` is within 1.0 +/- 2% (fix64).

    The 1e-9 epsilon keeps an exactly-on-the-boundary ratio
    (30.6s / 30.0s = 1.020000000000000018 in float) inside
    the band it mathematically belongs to."""
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and abs(value - 1.0) \
        <= DURATION_RATIO_TOLERANCE + 1e-9


def duration_ratio_diagnosis(requested_seconds, measured_seconds,
                             *, frames=None, expected_frames=None,
                             fps=60, measured_fps=None,
                             replay_speed=None) -> dict:
    """Unit-mismatch diagnosis for a game recording (fix66).

    The PC take measured 5.22x the requested duration.  That
    number alone cannot distinguish (a) the right frames with
    stretched timestamps, (b) 5.22x too many frames (the
    engine recorded a longer window), or (c) a fixed unit
    factor -- the frame count can.  Pure function returning
    requested/measured seconds, the ratio, frame ratio,
    implied fps, a classification, ranked cause candidates
    with their evidence, and the next checks.  It diagnoses;
    it never rescues the take (fix64 discard stands)."""
    def _opt(value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None
    requested = _opt(requested_seconds)
    measured = _opt(measured_seconds)
    frames_v = _opt(frames)
    fps_v = _opt(fps) or 60.0
    expected = _opt(expected_frames)
    if expected is None and requested:
        expected = requested * fps_v
    ratio = (measured / requested
             if requested and measured else None)
    frame_ratio = (frames_v / expected
                   if frames_v is not None and expected else None)
    implied_fps = (frames_v / measured
                   if frames_v is not None and measured else None)
    stretch = (ratio / frame_ratio
               if ratio and frame_ratio else None)
    candidates = []

    def candidate(code, description, likelihood, evidence):
        candidates.append({
            "code": code, "description_ja": description,
            "likelihood": likelihood, "evidence": evidence})

    if ratio is None:
        classification = "unmeasured"
    elif duration_ratio_within_tolerance(ratio):
        classification = "ok"
    elif ratio < 1.0:
        classification = "short"
        candidate(
            "window_short_or_speed",
            "要求より短い録画です。endTimeが早く効いたか、"
            "replaySpeedが1より大きく効いた可能性があります。",
            "medium",
            f"duration比{ratio:.2f}倍")
    elif frame_ratio is not None and abs(frame_ratio - 1.0) <= 0.05:
        classification = "timestamp_stretch"
        candidate(
            "render_rate_timestamps",
            "フレーム数は要求どおりなのに再生時間が伸びて"
            "います。enforceFrameRateのフレームステップが"
            "効かず、実描画レートでタイムスタンプが刻まれた"
            "疑いが強いです（負荷で実効fpsが落ちた分だけ"
            "伸びます）。",
            "high",
            f"フレーム比{frame_ratio:.2f}倍／実効"
            f"{implied_fps:.1f}fps" if implied_fps else
            f"フレーム比{frame_ratio:.2f}倍")
        candidate(
            "timebase_misread",
            "webmのタイムスタンプ尺度（time_base）を"
            "ffprobe/変換側が読み違えている可能性。"
            "streamのtime_baseとr_frame_rateを確認して"
            "ください。",
            "medium",
            f"伸び率{stretch:.2f}倍" if stretch else "")
    elif frame_ratio is not None and ratio and \
            abs(frame_ratio / ratio - 1.0) <= 0.05:
        classification = "extra_frames"
        candidate(
            "window_longer_than_requested",
            "フレーム数も同じ倍率で多いため、エンジンが"
            "要求より長い区間を録画しています。startTime/"
            "endTimeの単位・値、または終了判定（endTimeで"
            "止まらず完了待ちまで録り続けた）を疑います。",
            "high",
            f"フレーム比{frame_ratio:.2f}倍≒duration比"
            f"{ratio:.2f}倍")
        candidate(
            "replay_speed_inverse",
            "replaySpeed解釈差の可能性（fix66で送信停止済み。"
            "この診断が出る場合は旧方式の記録か、"
            f"1/{ratio:.2f}={1.0 / ratio:.3f}倍速相当の"
            "別要因を確認してください）。",
            "medium",
            f"replaySpeed送信値={replay_speed}")
    elif frame_ratio is not None:
        classification = "mixed"
        candidate(
            "mixed_frames_and_timestamps",
            "フレーム数とタイムスタンプの両方がずれています。"
            "区間長と描画レートの両方を確認してください。",
            "medium",
            f"フレーム比{frame_ratio:.2f}倍／伸び率"
            f"{stretch:.2f}倍" if stretch else
            f"フレーム比{frame_ratio:.2f}倍")
    else:
        classification = "duration_only"
        candidate(
            "frames_unmeasured",
            "フレーム数が測れていないため、タイムスタンプ"
            "伸びか区間長か切り分けられません。-count_frames"
            "の実測が必要です。",
            "medium", f"duration比{ratio:.2f}倍")
    # Fixed unit/fps factor check: a clean factor (60/30,
    # 60/24, replaySpeed 0.5/0.25 inverse...) would point at
    # a unit conversion; 5.22x matches none of them, which
    # itself is evidence for a load-dependent rate.
    if ratio and classification not in ("ok", "unmeasured"):
        known = {2.0: "60/30fps or replaySpeed0.5",
                 2.5: "60/24fps", 4.0: "60/15fps or "
                 "replaySpeed0.25", 5.0: "60/12fps",
                 6.0: "60/10fps", 1000.0: "ms/秒の単位違い"}
        match = next((name for factor, name in known.items()
                      if abs(ratio / factor - 1.0) <= 0.02), None)
        candidate(
            "fixed_unit_factor",
            (f"既知の固定倍率（{match}）に一致します。"
             "単位・fps変換の取り違えが疑われます。"
             if match else
             "既知の固定倍率（60/30・60/24・replaySpeed逆数・"
             "ms/秒等）のどれにも一致しません。固定の単位違い"
             "より、負荷で変わる実描画レート由来の伸びが"
             "疑われます。"),
            "high" if match else "low",
            f"duration比{ratio:.3f}倍")
    order = {"high": 0, "medium": 1, "low": 2}
    candidates.sort(key=lambda c: order.get(c["likelihood"], 3))
    return {
        "requested_seconds": (round(requested, 3)
                              if requested else None),
        "measured_seconds": (round(measured, 3)
                             if measured else None),
        "duration_ratio": round(ratio, 4) if ratio else None,
        "frames": int(frames_v) if frames_v is not None else None,
        "expected_frames": (round(expected, 1)
                            if expected else None),
        "frame_ratio": (round(frame_ratio, 4)
                        if frame_ratio else None),
        "implied_fps": (round(implied_fps, 2)
                        if implied_fps else None),
        "measured_fps": _opt(measured_fps),
        "timestamp_stretch_ratio": (round(stretch, 4)
                                    if stretch else None),
        "classification": classification,
        "cause_candidates": candidates,
        "next_checks_ja": [
            "送信した録画リクエスト（startTime/endTime/"
            "framesPerSecond/replaySpeed/enforceFrameRate）の"
            "実値をログで確認する",
            "ffprobeのstream time_base / r_frame_rate / "
            "avg_frame_rateとフレーム実数を突き合わせる",
            "同じ区間を短くして再録画し、倍率が区間長に"
            "比例するか（区間長）一定か（単位）を見る",
        ],
    }


def game_recording_enabled(env=None) -> bool:
    """Whether game-side recording is the primary filming path.

    fix51 (Aimin 2026-12-13: lolnam方式でやろう): default ON.
    Only an explicit ``MONTAGE_GAME_RECORDING`` = 0/false/off/no
    (case and surrounding space ignored) disables it; unset or
    anything else keeps the game-side path primary, with the
    conventional screen-capture take as the per-take fallback."""
    source = os.environ if env is None else env
    value = source.get(_ENV_VAR)
    if value is None:
        return True
    return str(value).strip().lower() not in _DISABLED_VALUES


def _finite(value, what):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} が数値ではありません: {value!r}") \
            from None
    if not math.isfinite(number):
        raise ValueError(f"{what} が有限値ではありません: {value!r}")
    return number


def normalize_recording_path(path) -> str:
    """Recording output path as the client expects a string.

    fix53: live_capture passes a pathlib.Path (WindowsPath on
    the PC); the old isinstance(path, str) check rejected every
    take before anything was sent, so game-side recording
    never ran and all takes fell back to screen capture
    (duplicate frames 35-88%).  Accept str / os.PathLike,
    reject bytes/None/empty, and send native separators for
    drive-letter paths (E:/... -> E:\\...)."""
    if isinstance(path, (bytes, bytearray)) or path is None:
        raise ValueError(f"録画先パスが不正です: {path!r}")
    try:
        text = os.fspath(path)
    except TypeError:
        raise ValueError(f"録画先パスが不正です: {path!r}") from None
    if isinstance(text, bytes) or not str(text).strip():
        raise ValueError(f"録画先パスが不正です: {path!r}")
    text = str(text).strip()
    if len(text) >= 3 and text[1] == ":" and text[2] in "/\\" \
            and text[0].isalpha():
        text = text.replace("/", "\\")
    return text


def build_recording_request(path, start, end, *, fps=60,
                            width=1920, height=1080,
                            codec="webm", enforce_frame_rate=False,
                            replay_speed=1.0, lossless=True,
                            send_replay_speed=None) -> dict:
    """Validated /replay/recording POST body (recording=True).

    fix66: byte-for-byte the official LeagueDirector request
    (research/leaguedirector-analysis.md): recording, codec,
    startTime, endTime, framesPerSecond, enforceFrameRate,
    lossless, path -- and nothing else.  width/height/
    replaySpeed exist in the schema but the official UI
    never sends them; our extra replaySpeed=1.0 is the prime
    suspect for the 5.22x duration stretch (engine-side
    interpretation difference), so they are no longer sent.
    The width/height/replay_speed parameters remain accepted
    (and validated) for caller compatibility but are NOT
    put on the wire.  Raises ValueError on any out-of-range
    value instead of sending a guess to the client."""
    path = normalize_recording_path(path)
    start = _finite(start, "startTime")
    end = _finite(end, "endTime")
    if start < 0 or end <= start:
        raise ValueError(f"録画区間が不正です: {start}..{end}")
    if codec not in _CODECS:
        raise ValueError(
            f"codec が不正です: {codec!r}（{sorted(_CODECS)}）")
    if fps is not None:
        fps = _finite(fps, "framesPerSecond")
        if not 1 <= fps <= 240:
            raise ValueError(
                f"framesPerSecond が範囲外です: {fps}")
    for what, value in (("width", width), ("height", height)):
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 16 <= value <= 7680:
            raise ValueError(f"{what} が不正です: {value!r}")
    replay_speed = _finite(replay_speed, "replaySpeed")
    if not 0.05 <= replay_speed <= 8.0:
        raise ValueError(f"replaySpeed が範囲外です: {replay_speed}")
    # width/height/replay_speed validated above, deliberately
    # not sent (official LeagueDirector parity, fix66).
    # send_replay_speed is the P0 experiment opt-in only
    # (+replaySpeed one-variable test); default sends none.
    del width, height, replay_speed
    body = {
        "recording": True,
        "codec": codec,
        "startTime": start,
        "endTime": end,
        "enforceFrameRate": bool(enforce_frame_rate),
        "lossless": bool(lossless),
        "path": path,
    }
    if fps is not None:
        # fix68 variant A omits framesPerSecond entirely.
        body["framesPerSecond"] = fps
    if send_replay_speed is not None:
        speed = _finite(send_replay_speed, "replaySpeed")
        if not 0.05 <= speed <= 8.0:
            raise ValueError(
                f"replaySpeed が範囲外です: {speed}")
        body["replaySpeed"] = speed
    return body


class GameRecordingError(RuntimeError):
    """Game-side recording failed; caller falls back per take.

    fix56: carries ``diagnostics`` (wait/completion/output
    evidence) so a failure never discards what was measured."""

    def __init__(self, message, diagnostics=None):
        super().__init__(message)
        self.diagnostics = dict(diagnostics or {})


class GameRecordingProbeError(ValueError):
    """Probe mismatch; ``evidence`` keeps every measured value.

    fix56 (0153): the old probe raised on duration first and
    threw away frames/fps/codec, so nobody could tell whether
    the frame count was right and only timestamps stretched
    (~3.8x) or the frame count itself was ~3.8x.  Subclasses
    ValueError so existing callers keep working."""

    def __init__(self, message, evidence=None):
        super().__init__(message)
        self.evidence = dict(evidence or {})
        self.diagnostics = {"probe": self.evidence,
                            "reason": str(message)}


def _evidence_duration_ratio(reason):
    """Measured duration_ratio carried on an exception, or None.

    Checks the probe ``evidence`` first, then the merged
    ``game_recording_diagnostics`` / ``diagnostics`` probe, so
    classification works even when the message text is generic.
    A ratio is also derived from duration/expected_seconds
    when only those were recorded."""
    for attr in ("evidence", "game_recording_diagnostics",
                 "diagnostics"):
        value = getattr(reason, attr, None)
        if not isinstance(value, dict):
            continue
        probe = value.get("probe") if isinstance(
            value.get("probe"), dict) else value
        ratio = probe.get("duration_ratio")
        if ratio is None:
            try:
                ratio = (float(probe["duration"])
                         / float(probe["expected_seconds"]))
            except (KeyError, TypeError, ValueError,
                    ZeroDivisionError):
                ratio = None
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            continue
        if math.isfinite(ratio):
            return ratio
    return None


def classify_game_recording_failure(reason) -> str:
    """Stable failure category for the circuit breaker.

    Numbers differ every take (14.55s, 18.69s, ...), so the
    breaker must compare categories, not raw messages.
    fix64: a duration_ratio outside 1.0 +/- 2% is its own
    category (``duration_ratio_mismatch``) -- deterministic
    for the session, so the breaker opens on the first one.
    It is recognised from the probe evidence when present,
    not only from the message wording."""
    ratio = _evidence_duration_ratio(reason)
    if ratio is not None and not \
            duration_ratio_within_tolerance(ratio):
        return "duration_ratio_mismatch"
    text = str(reason or "")
    if "duration_ratio異常" in text \
            or "duration_ratio_mismatch" in text:
        return "duration_ratio_mismatch"
    if "長さが違います" in text or "duration" in text.lower():
        return "duration_mismatch"
    if "フレーム数" in text:
        return "frame_count_mismatch"
    if "解像度" in text:
        return "resolution_mismatch"
    if "実効fps" in text:
        return "effective_fps_too_low"
    if "fpsが違います" in text:
        return "fps_mismatch"
    if "ffprobe" in text or "probe" in text.lower():
        return "probe_unreadable"
    if "終わりません" in text or "timeout" in text.lower():
        return "timeout"
    if "変換に失敗" in text:
        return "convert_failed"
    if "開始" in text or "無効化" in text:
        return "start_failed"
    if "キーフレーム" in text:
        return "sequence_unavailable"
    # Unknown: strip digits so repeated same-shape errors match.
    import re as _re
    return "other:" + _re.sub(r"[0-9][0-9.,]*", "#", text)[:120]


class GameRecordingCircuitBreaker:
    """Stop wasting takes on a systematically failing path.

    fix56 (0153): 16/16 takes failed for the same reason and
    every one was retried game-side.  After ``threshold``
    consecutive failures of the same category in one session
    the breaker opens and the caller goes straight to the
    conventional take.  A success (or a different failure
    category) resets the streak.

    fix64: DETERMINISTIC_FAILURE_CATEGORIES (duration_ratio
    outside 1.0 +/- 2%, measured 4.0-4.5x on the PC) open the
    breaker on the FIRST failure -- the client stamps every
    take the same wrong way in a session, so two more wasted
    game-side takes would only re-prove it before the same
    conventional fallback."""

    def __init__(self, threshold=3):
        self.threshold = max(1, int(threshold))
        self.consecutive = 0
        self.category = ""
        self.last_reason = ""
        self.open = False
        self.opened_immediately = False
        self.total_failures = 0
        self.total_successes = 0

    def record_failure(self, reason) -> bool:
        """Count one failure; True when the breaker is open."""
        category = classify_game_recording_failure(reason)
        if category == self.category:
            self.consecutive += 1
        else:
            self.category = category
            self.consecutive = 1
        self.last_reason = str(reason or "")
        self.total_failures += 1
        if category in DETERMINISTIC_FAILURE_CATEGORIES:
            self.open = True
            self.opened_immediately = True
        elif self.consecutive >= self.threshold:
            self.open = True
        return self.open

    def record_success(self):
        self.consecutive = 0
        self.category = ""
        self.last_reason = ""
        self.total_successes += 1
        # An open breaker stays open for the session; success
        # cannot happen while open because takes are skipped.

    @property
    def diagnostics(self):
        return {"open": self.open,
                "threshold": self.threshold,
                "consecutive_same_reason": self.consecutive,
                "failure_category": self.category,
                "last_reason": self.last_reason,
                "total_failures": self.total_failures,
                "total_successes": self.total_successes,
                "opened_immediately": self.opened_immediately,
                "deterministic_categories": sorted(
                    DETERMINISTIC_FAILURE_CATEGORIES)}


def preserve_failed_webm(webm):
    """Keep exactly one failed webm as ``*-game-failed.webm``.

    fix56: the failed file is the evidence that distinguishes
    stretched timestamps from extra frames; the next take must
    not overwrite it.  If a preserved file already exists it
    is kept untouched (the caller deletes the new webm).
    Returns the preserved path string, or None when there is
    no non-empty webm to keep."""
    from pathlib import Path as _Path
    src = _Path(webm)
    try:
        if not src.is_file() or src.stat().st_size <= 0:
            return None
    except OSError:
        return None
    stem = src.stem
    if stem.endswith("-game"):
        failed = src.with_name(stem + "-failed" + src.suffix)
    else:
        failed = src.with_name(stem + "-game-failed" + src.suffix)
    if failed.exists():
        return str(failed)
    try:
        src.rename(failed)
    except OSError:
        return None
    return str(failed)


def score_game_recording_take(*, frames=None, expected_frames=None,
                              fps=None, duplicate_ratio=None,
                              width=None, height=None,
                              duration=None, expected_seconds=None,
                              audio_seconds=None,
                              retime_applied=False) -> dict:
    """Self-scorer / quality gate for one game-recorded take.

    fix56 (Claude perfect-10 P0, scoped to what this layer can
    measure): duplicate frames <0.5%, 60fps CFR, frame count
    within +/-2% (zero dropped frames), 1920x1080, duration
    on expectation, A/V length difference recorded (take-level
    gate <=100ms; the <=20ms final-export gate belongs to the
    render layer).  Occupancy /
    HUD / beat / colour are NOT measured here and are recorded
    as not_measured instead of being guessed.  ``passed`` is
    the gate verdict.  fix63: ``regenerate_recommended`` is
    always False -- duplicate frames and the other measured
    defects are deterministic for the same shot/camera, so a
    retake reproduces them (1842); the take is repaired
    (single-frame glitches), accepted with the verdict
    recorded, or the caller switches to conventional filming.
    The key is kept so existing diagnostics readers do not
    break."""
    checks = []

    def check(name, measured, target, passed, weight):
        checks.append({"name": name, "measured": measured,
                       "target": target,
                       "passed": None if passed is None
                       else bool(passed),
                       "weight": weight})

    if duplicate_ratio is None:
        check("duplicate_ratio", None,
              f"<{DUPLICATE_TARGET_RATIO}", None, 3.0)
    else:
        check("duplicate_ratio", duplicate_ratio,
              f"<{DUPLICATE_TARGET_RATIO}",
              duplicate_ratio < DUPLICATE_TARGET_RATIO, 3.0)
    # fix68: native rate -- >=30 passes, >=50 preferred;
    # frame expectation follows the measured rate.
    if fps is None:
        check("fps", None, ">=30", None, 2.0)
    else:
        check("fps", fps, ">=30(50+preferred)",
              fps >= MIN_EFFECTIVE_FPS, 2.0)
    want_frames = expected_frames
    if fps and expected_seconds:
        want_frames = expected_seconds * fps
    if frames is None or not want_frames:
        check("frames", frames, "expected±2%", None, 2.0)
    else:
        check("frames", frames,
              f"{want_frames:.0f}±2%",
              abs(frames - want_frames)
              <= max(12, want_frames * 0.02), 2.0)
    if width is None or height is None:
        check("resolution", None, "1920x1080", None, 1.0)
    else:
        check("resolution", f"{width}x{height}", "1920x1080",
              (width, height) == (1920, 1080), 1.0)
    if duration is None or not expected_seconds:
        check("duration", duration, "expected±0.35s", None, 1.0)
        check("duration_ratio", None, "1.00±0.02", None, 2.0)
    else:
        check("duration", duration,
              f"{expected_seconds:.2f}±0.35s",
              abs(duration - expected_seconds) <= 0.35, 1.0)
        # fix64: the ratio is the hard gate.  A 4x take must
        # score as failed here too, not merely "long".
        ratio = duration / expected_seconds
        check("duration_ratio", round(ratio, 4), "1.00±0.02",
              duration_ratio_within_tolerance(ratio), 2.0)
    if audio_seconds is None or duration is None:
        check("av_length_diff_ms", None, "<=100ms(take)", None, 1.0)
    else:
        diff_ms = abs(audio_seconds - duration) * 1000.0
        check("av_length_diff_ms", round(diff_ms, 3),
              "<=100ms(take)", diff_ms <= 100.0, 1.0)
    measured = [c for c in checks if c["passed"] is not None]
    total_weight = sum(c["weight"] for c in measured)
    score = (10.0 * sum(c["weight"] for c in measured
                        if c["passed"]) / total_weight
             if total_weight else 0.0)
    failures = [c["name"] for c in measured if not c["passed"]]
    passed = bool(measured) and not failures
    return {
        "score_out_of_10": round(score, 3),
        "passed": passed,
        "checks": checks,
        "failures": failures,
        "duplicate_target_ratio": DUPLICATE_TARGET_RATIO,
        "retime_applied": bool(retime_applied),
        "regenerate_recommended": False,  # fix63: no retakes
        "not_measured": ["occupancy", "hud_cursor_residue",
                         "beat_offset", "colour_luma_saturation",
                         "kill_visibility"],
        "basis": "measured_take_qa_only",
    }


def retime_eligible(evidence, *, fps=60) -> bool:
    """True only for a SMALL timestamp correction (fix64).

    All of these must hold: frame count within +/-2% of
    expectation, ``duration_ratio`` within 1.0 +/- 2%, and
    the absolute duration error large enough to matter
    (>0.35s, i.e. a long take slightly stretched/compressed;
    inside 0.35s the normal gate already passes it without
    retime).  Repacking frames at 60fps
    (setpts=N/(60*TB)) then restores the intended timing
    with the first frame still at t=0.

    fix56 rescued ANY stretched duration this way, including
    the real-machine 4.0-4.5x takes; compressing those into
    shape shipped the flicker, so a ratio outside +/-2% is
    now never eligible -- probe_game_recording() discards
    the take and the caller falls back to conventional
    filming.  A frame count far from expectation is likewise
    never rescued."""
    try:
        frames = float(evidence["frames"])
        want = float(evidence["expected_frames"])
        duration = float(evidence["duration"])
        expected = float(evidence["expected_seconds"])
    except (KeyError, TypeError, ValueError):
        return False
    if want <= 0 or expected <= 0:
        return False
    if not all(math.isfinite(v)
               for v in (frames, want, duration, expected)):
        return False
    if abs(frames - want) > want * 0.02:
        return False
    if not duration_ratio_within_tolerance(
            duration / expected):
        return False
    return abs(duration - expected) > 0.35


class GameRecordingSession:
    """One start/stop cycle; never raises out of start/stop.

    ``diagnostics`` records what happened for logs/QA.  When
    the env gate is OFF (the default) start() is a no-op and
    nothing is sent.  The previous recording state is read
    first when the client reports it and restored on stop;
    a failed start disables the session without touching
    filming (the caller keeps the conventional take)."""

    def __init__(self, api, env=None, variant=None):
        self.api = api
        self.env = env
        self.variant = dict(variant) if variant else None
        self.experiment = (variant_experiment(variant)
                           if variant
                           else recording_experiment(env))
        self._playback_samples = []
        self.enabled = game_recording_enabled(env)
        self.started = False
        self._previous = None
        self.diagnostics = {
            "recording_method": RECORDING_METHOD,
            "recording_experiment": self.experiment,
            "status": "disabled_by_env" if not self.enabled
                      else "not_started",
            "unverified_on_real_machine": True,
            "blockers_ja": GAME_RECORDING_BLOCKERS_JA,
            "reason": "",
        }

    def start(self, path, start, end, **kwargs) -> bool:
        """Begin game-side recording; True when it is running."""
        if not self.enabled:
            return False
        if self.started:
            return True
        # Experiment defaults fill only unspecified kwargs:
        # baseline stays official 60/true/no-replaySpeed.
        kwargs.setdefault("fps", self.experiment["fps"])
        kwargs.setdefault(
            "enforce_frame_rate",
            self.experiment["enforce_frame_rate"])
        kwargs.setdefault(
            "lossless",
            self.experiment.get("lossless", True))
        if self.experiment["send_replay_speed"] is not None:
            kwargs.setdefault(
                "send_replay_speed",
                self.experiment["send_replay_speed"])
        try:
            request = build_recording_request(
                path, start, end, **kwargs)
        except ValueError as exc:
            self.diagnostics.update(status="disabled",
                                    reason=str(exc))
            return False
        try:
            previous = self.api.get("/replay/recording")
            if isinstance(previous, dict):
                self._previous = previous
        except Exception:
            # A client that cannot report state may still
            # accept the start; restore then just stops.
            self._previous = None
        # fix66 official procedure: playback.play() (paused=
        # False, no seek, no speed) immediately before the
        # recording POST.  Starting from paused is candidate
        # #2 for the 5.22x stretch.  An api without
        # set_playback (test fakes) records that fact instead
        # of silently claiming the official procedure ran.
        play = getattr(self.api, "set_playback", None)
        played = False
        if callable(play) and \
                self.experiment["play_before_recording"]:
            try:
                play(paused=False)
                played = True
            except Exception as exc:
                self.diagnostics.update(
                    status="disabled",
                    reason=("ゲーム側録画前の再生開始"
                            f"（playback.play）に失敗: {exc}"))
                return False
        try:
            self.api.post("/replay/recording", request)
        except Exception as exc:
            self.diagnostics.update(
                status="disabled",
                reason=f"ゲーム側録画の開始失敗のため無効化: {exc}")
            return False
        self.started = True
        self.diagnostics.update(
            status="recording", reason="",
            request=dict(request),
            recording_method=RECORDING_METHOD,
            recording_experiment=self.experiment,
            recording_variant=(self.variant or {}).get("name"),
            playback_play_before_recording=played)
        return True

    def stop(self) -> bool:
        """Stop recording and restore prior state; never raises."""
        if not self.started:
            return True
        self.started = False
        try:
            if self._previous is not None:
                restore = dict(self._previous)
                restore["recording"] = bool(
                    restore.get("recording", False))
                self.api.post("/replay/recording", restore)
            else:
                self.api.post("/replay/recording",
                              {"recording": False})
        except Exception as exc:
            self.diagnostics.update(
                status="stop_failed",
                reason=f"ゲーム側録画の停止失敗: {exc}")
            return False
        # fix56: do not erase finished/timeout evidence.
        if self.diagnostics.get("status") in (
                "recording", "not_started", None):
            self.diagnostics["status"] = "stopped"
        return True

    def wait_finished(self, path, *, timeout, stop=None,
                      poll_seconds=0.5, sleep=time.sleep,
                      clock=time.monotonic):
        """Wait until the client finishes recording ``path``.

        Completion evidence, strongest first: the client reports
        ``recording`` True and then False with a non-empty file;
        or it reports False after a grace period with a stable
        non-empty file; or (client cannot report state) the file
        size is stable across several polls.  Anything else --
        timeout, user stop, file never appearing -- raises
        GameRecordingError so the caller falls back to the
        conventional take.  The completion basis is recorded in
        diagnostics; the real-machine shape of the completion
        signal is unverified, so no basis is treated as proof
        beyond the later ffprobe of the file itself."""
        from pathlib import Path as _Path
        out = _Path(path)
        started = clock()
        seen_recording = False
        last_size = -1
        stable = 0
        polls = 0
        basis = ""
        # fix56: completion evidence must survive failure too.
        self.diagnostics.update(wait_seconds=0.0, wait_polls=0,
                                output_bytes=0,
                                completion_basis="")
        while True:
            elapsed = clock() - started
            if stop is not None and stop.is_set():
                self.diagnostics.update(
                    status="cancelled",
                    wait_seconds=round(elapsed, 3),
                    wait_polls=polls,
                    output_bytes=max(0, last_size),
                    completion_basis=basis or "cancelled")
                raise GameRecordingError(
                    "CANCELLED_NO_RETRY",
                    diagnostics=self.diagnostics)
            if elapsed > timeout:
                self.diagnostics.update(
                    status="timeout",
                    wait_seconds=round(elapsed, 3),
                    wait_polls=polls,
                    output_bytes=max(0, last_size),
                    completion_basis=basis or "timeout",
                    reason=(f"ゲーム側録画が{timeout:.0f}秒以内に"
                            "終わりませんでした"))
                raise GameRecordingError(
                    self.diagnostics["reason"],
                    diagnostics=self.diagnostics)
            polls += 1
            # P0 measurement: playback.time vs wall clock.
            playback = getattr(self.api, "playback", None)
            if callable(playback):
                try:
                    state_pb = playback()
                    if isinstance(state_pb, dict) and isinstance(
                            state_pb.get("time"), (int, float)):
                        self._playback_samples.append(
                            (clock(), float(state_pb["time"])))
                except Exception:
                    pass
            recording = None
            try:
                state = self.api.get("/replay/recording")
                if isinstance(state, dict) and \
                        isinstance(state.get("recording"), bool):
                    recording = state["recording"]
            except Exception:
                recording = None
            if recording:
                seen_recording = True
            try:
                size = out.stat().st_size
            except OSError:
                size = -1
            if size > 0 and size == last_size:
                stable += 1
            else:
                stable = 0
            last_size = size
            self.diagnostics.update(
                wait_seconds=round(elapsed, 3), wait_polls=polls,
                output_bytes=max(0, size),
                completion_basis=basis,
                playback_slope=playback_slope(
                    self._playback_samples))
            if size > 0 and recording is False and seen_recording:
                basis = "client_reported_finished"
            elif size > 0 and recording is False and \
                    elapsed >= 2.0 and stable >= 2:
                basis = "client_idle_file_stable"
            elif size > 0 and recording is None and stable >= 4:
                basis = "file_size_stable_no_state"
            if basis:
                self.diagnostics.update(
                    status="finished",
                    wait_seconds=round(elapsed, 3),
                    wait_polls=polls,
                    output_bytes=size,
                    completion_basis=basis)
                return dict(self.diagnostics)
            sleep(poll_seconds)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.stop()
        return False


# fix46 wiring advance (harsh review #7): the take adapter.
# Design decided there: game audio falls back to the dor
# recording audio (segment audio already comes from the
# recording), and QA evidence is synthesized from an ffprobe
# of the recorded file (duration / frame count / resolution)
# instead of rig observations.  What remains unverified is
# only the real-machine output shape (webm path semantics);
# fix51: wired as primary; probe_game_recording() is the
# measured gate before a game-recorded take is accepted.
def _header_frames_trusted(frames, duration, rate, *,
                           expected_seconds, fps):
    """Whether header ``nb_frames`` may replace -count_frames.

    fix59 speed: -count_frames decodes the whole take just to
    count it.  A header count is trusted ONLY to pass, and
    only when everything cross-checks: frames/duration/rate
    mutually consistent (within max(12, 2%) frames) AND the
    shape is exactly one the gate accepts.  fix64 aligns
    that shape with retime_eligible(): duration_ratio within
    1.0 +/- 2% AND frames within +/-2% of expectation --
    the old "stretched long" retime shape (4x takes trusted
    from the header alone) is gone; such a header now falls
    back to the exact -count_frames decode and the probe
    then discards the take on the ratio gate.  Any doubt --
    missing/inconsistent header, or a header that would FAIL
    the gate -- likewise falls back to the exact count, so a
    lying header can neither pass a bad take nor reject a
    good one.  (WebM carries no nb_frames, so game webm
    still counts exactly; MP4 re-probes skip the decode.)"""
    if not frames or frames <= 0 or not rate or rate <= 0 \
            or not duration or duration <= 0 \
            or not expected_seconds or expected_seconds <= 0:
        return False
    if abs(frames - duration * rate) > max(12, frames * 0.02):
        return False
    if not duration_ratio_within_tolerance(
            duration / expected_seconds):
        return False
    want = expected_seconds * fps
    if abs(frames - want) > want * 0.02:
        return False
    if abs(duration - expected_seconds) <= 0.35:
        return abs(rate - fps) <= 1.0
    # Small-retime shape only (ratio already within +/-2%
    # above, frames within +/-2%): convert repacks to fps.
    return retime_eligible(
        {"frames": frames, "expected_frames": want,
         "duration": duration,
         "expected_seconds": expected_seconds}, fps=fps)


def probe_game_recording(path, ffprobe, *, expected_seconds,
                         fps=60, width=1920, height=1080,
                         runner=None,
                         measure_frame_intervals=False):
    """ffprobe evidence for a game-recorded file, or raise.

    Returns evidence when the file really is a full-size
    ~60fps video of the expected length.  fix64 hard gate:
    ``duration_ratio`` must be within 1.0 +/- 2%; outside
    that (the real-machine 4.0-4.5x takes) this raises
    GameRecordingProbeError and the take is discarded --
    never retime-compressed -- so the caller falls back to
    conventional filming (live_capture records the reason
    and the circuit breaker opens after this one failure).
    Inside the ratio band, an absolute error >0.35s with
    frames within +/-2% is accepted with
    ``retime_required=True`` as a small correction only.
    fix56: every mismatch raises with message AND
    ``evidence`` carrying duration/frames/fps/codec/
    resolution plus the expected values -- evidence is
    never discarded.  A frame count far from expectation
    still fails -- never a guessed pass.

    fix59 speed: a cheap header probe runs first; when its
    ``nb_frames`` passes _header_frames_trusted (consistent
    ratio/frames shape, fix64) the full-decode -count_frames
    probe is skipped.  Otherwise the exact count probe runs
    as before.  Evidence records ``frames_source``
    ("header_nb_frames" / "count_frames"), ``header_nb_frames``
    and ``probe_seconds`` for phase timers."""
    import json as _json
    import subprocess as _sp
    from fractions import Fraction as _Frac
    expected = _finite(expected_seconds, "expected_seconds")
    if expected <= 0:
        raise ValueError("expected_seconds が不正です")
    run = runner or _sp.run
    probe_started = time.monotonic()
    want_frames = expected * fps
    base = {"recording_method": RECORDING_METHOD,
            "recording_experiment": recording_experiment(),
            "expected_seconds": expected,
            "expected_frames": want_frames,
            "expected_fps": fps,
            "expected_width": width, "expected_height": height,
            "path": str(path)}

    def _probe(count):
        entries = ("stream=codec_name,width,height,"
                   "avg_frame_rate,r_frame_rate,time_base,"
                   "nb_frames"
                   + (",nb_read_frames" if count else ""))
        return run(
            [str(ffprobe), "-hide_banner", "-v", "error",
             "-protocol_whitelist", "file,pipe",
             "-select_streams", "v:0"]
            + (["-count_frames"] if count else [])
            + ["-show_entries", entries,
               "-show_entries", "format=duration",
               "-of", "json", str(path)],
            capture_output=True, text=True, timeout=300)

    def _parse(proc, frames_key):
        info = _json.loads(proc.stdout)
        stream = info["streams"][0]
        return (stream, float(info["format"]["duration"]),
                int(stream[frames_key]),
                int(stream["width"]), int(stream["height"]),
                float(_Frac(stream["avg_frame_rate"])))

    proc = _probe(count=False)
    if proc.returncode:
        raise GameRecordingProbeError(
            "ゲーム側録画をffprobeで読めません: "
            + (proc.stderr or "")[-300:]
            + f"（期待 {expected:.2f}秒/約{want_frames:.0f}フレーム"
              f"/{fps}fps/{width}x{height}）",
            evidence={**base, "ffprobe_returncode": proc.returncode})
    header_frames = None
    frames_source = "count_frames"
    try:
        stream, duration, header_frames, w, h, rate = _parse(
            proc, "nb_frames")
    except Exception:
        header_frames = None
    if header_frames is not None and (w, h) == (width, height) \
            and _header_frames_trusted(
                header_frames, duration, rate,
                expected_seconds=expected, fps=fps):
        frames = header_frames
        frames_source = "header_nb_frames"
    else:
        proc = _probe(count=True)
        if proc.returncode:
            raise GameRecordingProbeError(
                "ゲーム側録画をffprobeで読めません: "
                + (proc.stderr or "")[-300:]
                + f"（期待 {expected:.2f}秒/約{want_frames:.0f}"
                  f"フレーム/{fps}fps/{width}x{height}）",
                evidence={**base,
                          "ffprobe_returncode": proc.returncode,
                          "header_nb_frames": header_frames})
        try:
            stream, duration, frames, w, h, rate = _parse(
                proc, "nb_read_frames")
        except Exception as exc:
            raise GameRecordingProbeError(
                f"ゲーム側録画のprobe結果が不正です: {exc}"
                f"（期待 {expected:.2f}秒/約{want_frames:.0f}"
                f"フレーム/{fps}fps/{width}x{height}）",
                evidence={**base,
                          "header_nb_frames": header_frames}) from exc
    evidence = {**base,
                "duration": duration, "frames": frames,
                "nb_frames": frames,
                "effective_fps": (frames / duration
                                  if duration else None),
                "width": w, "height": h, "fps": rate,
                "codec": stream.get("codec_name"),
                "duration_ratio": (duration / expected
                                   if expected else None),
                "frame_delta": frames - want_frames,
                "frames_source": frames_source,
                "header_nb_frames": header_frames,
                "probe_seconds": round(
                    time.monotonic() - probe_started, 3),
                "stream_time_base": stream.get("time_base"),
                "stream_r_frame_rate":
                    stream.get("r_frame_rate"),
                # fix66: 5.22x unit-mismatch diagnosis
                # (requested/measured/ratio/cause candidates)
                # rides in every probe evidence, pass or fail.
                "duration_ratio_diagnosis":
                    duration_ratio_diagnosis(
                        expected, duration, frames=frames,
                        expected_frames=want_frames, fps=fps,
                        measured_fps=rate),
                "duration_ratio_tolerance":
                    DURATION_RATIO_TOLERANCE,
                "duration_ratio_within_tolerance": bool(
                    expected and duration_ratio_within_tolerance(
                        duration / expected)),
                "retime_required": False}
    evidence["retime_eligible"] = retime_eligible(
        evidence, fps=fps)
    # P0: frame-interval distribution from packet PTS
    # (no decode).  Failure leaves None -- never a guess.
    evidence["frame_intervals"] = None
    if measure_frame_intervals:
        try:
            proc_pts = run(
                [str(ffprobe), "-hide_banner", "-v", "error",
                 "-protocol_whitelist", "file,pipe",
                 "-select_streams", "v:0",
                 "-show_entries", "packet=pts_time",
                 "-of", "csv=p=0", str(path)],
                capture_output=True, text=True, timeout=300)
            if not proc_pts.returncode:
                pts = [float(line) for line in
                       proc_pts.stdout.splitlines()
                       if line.strip()]
                if len(pts) >= 2:
                    evidence["frame_intervals"] = \
                        frame_interval_stats(pts, fps=fps)
        except Exception:
            evidence["frame_intervals"] = None
    detail = (f"実測 duration={duration:.2f}秒 frames={frames} "
              f"fps={rate:.3f} codec={evidence['codec']} "
              f"{w}x{h}（期待 {expected:.2f}秒/"
              f"約{want_frames:.0f}フレーム/{fps}fps/"
              f"{width}x{height}、"
              f"duration比={evidence['duration_ratio']:.2f}倍）")
    if (w, h) != (width, height):
        raise GameRecordingProbeError(
            f"ゲーム側録画の解像度が違います: {w}x{h}"
            f"（期待 {width}x{height}）。{detail}",
            evidence=evidence)
    if not evidence["duration_ratio_within_tolerance"]:
        # fix64 root-cause gate: discard, do not compress.
        # The caller (live_capture) catches this, records the
        # evidence, opens the breaker after this one failure,
        # and films the shot conventionally instead.
        evidence["deterministic_failure"] = True
        raise GameRecordingProbeError(
            f"ゲーム側録画の長さが違います"
            f"（duration_ratio異常）: {duration:.2f}秒"
            f"（期待 {expected:.2f}秒、duration比="
            f"{evidence['duration_ratio']:.2f}倍、許容"
            f"1.00±{DURATION_RATIO_TOLERANCE:.2f}倍）。"
            "retimeで圧縮して使わず破棄し、従来方式へ"
            f"切り替えます。{detail}",
            evidence=evidence)
    # fix68: effective-fps gate applies on every path --
    # the 09:22 take (3.30s/41f, 12.4fps) must fail here so
    # the next recording variant gets tried, whatever the
    # duration shape.  >=30 passes, >=50 is preferred.
    if not evidence["effective_fps"] or \
            evidence["effective_fps"] < MIN_EFFECTIVE_FPS:
        raise GameRecordingProbeError(
            f"ゲーム側録画の実効fpsが低すぎます: "
            f"{evidence['effective_fps']:.1f}fps"
            f"（frames={frames}、合格は"
            f"{MIN_EFFECTIVE_FPS:.0f}fps以上、"
            f"{PREFERRED_EFFECTIVE_FPS:.0f}fps以上が望ましい）。"
            f"{detail}", evidence=evidence)
    if abs(duration - expected) > 0.35:
        # fix67 VFR: ratio within tolerance is enough; PTS
        # resample preserves seconds, no frame-count retime.
        if evidence["duration_ratio_within_tolerance"]:
            return evidence
        if evidence["retime_eligible"]:
            # fix64 small correction only: ratio and frames
            # both already within +/-2%.  Convert repacks
            # from frame 0.
            evidence.update(
                retime_required=True,
                retime_basis=(
                    "duration_ratio_within_2pct_"
                    "frames_within_2pct"),
                retime_target_fps=fps,
                original_duration=duration,
                original_fps=rate)
            return evidence
        raise GameRecordingProbeError(
            f"ゲーム側録画の長さが違います: {duration:.2f}秒"
            f"（期待 {expected:.2f}秒）。{detail}",
            evidence=evidence)
    return evidence


def adapt_game_recording_take(path, ffprobe, *, shot_id,
                              expected_seconds, kill_offsets=()):
    """Take-evidence dict for a game-recorded take (fix46).

    Shape mirrors what production records for a conventional
    take closely enough for diagnostics/QA: source marker,
    probe evidence, event offsets as planned (enforceFrameRate
    output is frame-stepped from startTime, so kill offsets
    are exact by construction -- still marked unverified
    until a PC run confirms), and the audio fallback marker
    (dor recording audio, no native WAV)."""
    evidence = probe_game_recording(
        path, ffprobe, expected_seconds=expected_seconds)
    return {
        "shot_id": shot_id,
        "source": "game_recording",
        "recording_method": RECORDING_METHOD,
        "video": str(path),
        "audio": None,
        "audio_fallback": "recording",
        "qa": {"camera_style": "game_recording",
               "probe": evidence,
               "event_offsets": [float(k) for k in kill_offsets],
               "unverified_on_real_machine": True},
    }


def plan_game_recording_takes(requests, root):
    """fix50 wiring advance: per-take recording plan.

    ``requests`` is [(shot_id, start, end), ...] in match
    seconds.  Returns validated /replay/recording request
    bodies plus output paths under ``root``, so the filming
    session executes them take by take (fix51).  Pure
    planning here: sends nothing.
    """
    from pathlib import Path as _Path
    root = _Path(root)
    takes = []
    for shot_id, start, end in requests:
        out = root / f"{shot_id}-game.webm"
        takes.append({
            "shot_id": shot_id,
            "output": str(out),
            "request": build_recording_request(
                str(out), start, end),
            "expected_seconds": float(end) - float(start),
        })
    return {"enabled": game_recording_enabled(),
            "recording_method": RECORDING_METHOD,
            "takes": takes,
            "unverified_on_real_machine": True,
            "blockers_ja": GAME_RECORDING_BLOCKERS_JA}


def parse_freezedetect(stderr, *, fps=60):
    """Duplicate-frame estimate from freezedetect log lines.

    fix59: sums ``freeze_duration`` intervals (each frozen
    frame contributes ~1/fps) into an estimated duplicate
    count.  This is NOT equivalent to the take-QA measure
    (camera_diagnostics.measure_duplicate_ratio: 320x180 gray
    mean-abs-diff < 0.5) -- full-resolution freezedetect at
    n=0.002 has different sensitivity -- so it is recorded
    as an estimate with its basis, never as a gate verdict,
    until the QA owner calibrates it against the real
    measure.  Returns None when no freeze lines are present
    (measurement did not run / log unavailable)."""
    import re as _re
    durations = [float(v) for v in _re.findall(
        r"freeze_duration:\s*([0-9]*\.?[0-9]+)",
        stderr or "")]
    if not durations:
        return None
    freeze_seconds = sum(durations)
    return {"duplicate_frames_est": int(round(
                freeze_seconds * fps)),
            "freeze_seconds": round(freeze_seconds, 3),
            "freeze_intervals": len(durations),
            "basis": "freezedetect_n0.002_d0.01_during_convert",
            "equivalent_to_take_qa": False}


def convert_args(ffmpeg, src, dst, *, retime=False, fps=60,
                 encode_args=None, gpu_decode=False,
                 duplicate_check=False):
    """FFmpeg argv converting a game-recorded webm to the
    h264 MP4 shape the renderer expects (60fps CFR).

    fix64 retime (small correction only, probe-gated to
    duration_ratio within 1.0 +/- 2%): ``setpts=N/(60*TB),
    fps=60`` repacks frames back to 60fps.  It must never
    be used to compress a multi-x stretched take -- probe
    discards those.  Frame N=0 lands at t=0, so the sync
    point (start frame / kill offset) is preserved exactly;
    no frames are dropped or invented beyond CFR rounding.

    fix59 speed: ``encode_args`` splices a caller-resolved
    encoder (media.nvenc_cq_encode_args cq16, tail included)
    in place of the libx264 CRF12 default, and
    ``gpu_decode`` puts ``-hwaccel cuda`` on the input
    (NVDEC; frames download to system memory, so the retime
    filter still runs on CPU).  The default argv is byte-for-
    byte the old CPU conversion -- convert_game_recording
    owns the NVENC-or-fallback decision.

    ``duplicate_check=True`` folds a freezedetect pass into
    this same decode (frames pass through unchanged) instead
    of a separate full decode later; it needs info-level
    logging for the freeze lines, hence -v info -nostats.
    Opt-in only: see parse_freezedetect on why its estimate
    must not replace the take-QA gate uncalibrated."""
    args = [str(ffmpeg), "-hide_banner",
            "-v", "info" if duplicate_check else "error"]
    if duplicate_check:
        args += ["-nostats"]
    args += ["-nostdin", "-n", "-protocol_whitelist", "file,pipe"]
    if gpu_decode:
        args += ["-hwaccel", "cuda"]
    args += ["-i", str(src), "-an"]
    # fix67 (Aimin): enforce=false output is native-rate;
    # pass it through untouched -- no 60fps resample, no
    # frame-count renumber.  PTS/seconds carry timing.
    filters = ["setpts=PTS-STARTPTS"]
    if duplicate_check:
        filters.append("freezedetect=n=0.002:d=0.01")
    if filters:
        args += ["-vf", ",".join(filters)]
    args += ["-fps_mode", "passthrough"]
    if encode_args:
        # The adopted NVENC tail already pins -pix_fmt (the
        # form this GPU proved it accepts); appending yuv420p
        # after it could re-break an nv12-only adoption.
        args += [str(a) for a in encode_args]
    else:
        args += [
            # fix53: near-lossless intermediate (was CRF16);
            # segments re-encode after this, so do not spend
            # quality here.  Temporary file, size is fine.
            "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "12"]
    args += [
            # fix56 perfect-10: tag Rec.709 explicitly.
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709"]
    if not encode_args:
        args += ["-pix_fmt", "yuv420p"]
    return args + [str(dst)]


def record_game_take(api, output, start, end, *, stop=None,
                     progress=lambda _s: None, timeout=None,
                     env=None, variant=None, **request_kwargs):
    """Record one take game-side; raise GameRecordingError.

    Starts /replay/recording for [start, end] match seconds,
    waits for completion evidence, and always restores the
    previous recording state (even on failure/cancel).  The
    returned diagnostics dict is meant for the take QA /
    diagnostics JSON.  Success here only means a file was
    produced; the caller must still probe/convert it before
    accepting the take -- never a guessed pass."""
    output = normalize_recording_path(output)
    # The client may not create parent folders; make sure the
    # .autocine folder exists before asking it to write there.
    from pathlib import Path as _Path
    try:
        _Path(output).parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GameRecordingError(
            f"録画先フォルダを作れません: {output}（{exc}）")
    session = GameRecordingSession(api, env=env,
                                   variant=variant)
    if not session.enabled:
        raise GameRecordingError(
            "ゲーム側録画は無効化されています"
            "（MONTAGE_GAME_RECORDING=0）")
    duration = float(end) - float(start)
    if timeout is None:
        # enforceFrameRate rendering can run slower than real
        # time on a busy PC; allow generous headroom, bounded.
        timeout = max(180.0, duration * 8.0 + 60.0)
    progress("ゲーム側録画（lolnam方式）で撮影します"
             f"（{duration:.1f}秒、実機未検証・失敗時は従来撮影）")
    try:
        if not session.start(output, start, end, **request_kwargs):
            raise GameRecordingError(
                session.diagnostics.get("reason")
                or "ゲーム側録画を開始できませんでした")
        session.wait_finished(output, timeout=timeout, stop=stop)
    except Exception as exc:
        # fix56: failure keeps wait/completion/output evidence.
        diag = dict(session.diagnostics)
        diag["output"] = str(output)
        diag["expected_seconds"] = duration
        for key in ("wait_seconds", "completion_basis",
                    "output_bytes"):
            diag.setdefault(key, "" if key == "completion_basis"
                            else 0)
        if isinstance(exc, GameRecordingError):
            merged = {**diag, **(exc.diagnostics or {})}
            merged["output"] = str(output)
            merged["expected_seconds"] = duration
            exc.diagnostics = merged
            raise
        raise GameRecordingError(str(exc),
                                 diagnostics=diag) from exc
    finally:
        session.stop()
    diag = dict(session.diagnostics)
    diag["output"] = str(output)
    diag["expected_seconds"] = duration
    return diag


#: fix59: NVENC quality for the WebM->MP4 intermediate.
#: Near-lossless like the libx264 CRF12 it replaces (segments
#: re-encode after this); uncapped CQ, temporary file.
CONVERT_NVENC_CQ = 16


def convert_game_recording(ffmpeg, src, dst, *, runner=None,
                           retime=False, encoder="auto",
                           diagnostics=None,
                           duplicate_check=False):
    """Convert a game-recorded webm to renderer MP4, or raise.

    ``retime=True`` is the fix64 small timestamp correction
    (probe-gated to duration_ratio within +/-2%; see
    convert_args).  Callers must not pass it for a discarded
    ratio-abnormal take.

    fix59 speed: the conversion was libx264 CRF12 on CPU for
    every take (normal + direction angles, ~1h for 3 videos
    with the composite).  ``encoder="auto"`` (default) now
    resolves NVENC through media's probe ladder (cached per
    ffmpeg, so at most one probe per process -- usually
    already paid by tool/encoder resolution) and tries, in
    order: h264_nvenc cq16 with GPU decode (-hwaccel cuda),
    h264_nvenc cq16 with CPU decode (a VP9/NVDEC quirk must
    not cost the GPU encode), then the old libx264 CRF12.
    NVENC unavailable or any attempt failing falls through to
    the next; only the last failure raises, with every
    attempt recorded.  ``encoder="cpu"`` skips NVENC
    entirely; ``encoder="nvenc"`` still falls back (a take
    must never die for an encoder preference here -- the
    fallback is recorded, not silent).

    The return value stays the destination path string the
    callers already use; pass ``diagnostics={}`` to receive
    the timing/encoder record for phase timers:
    {encoder, nvenc_profile, cq, gpu_decode, convert_seconds,
    attempts: [{encoder, gpu_decode, seconds, ok, error}]}.
    The same record rides on the raised error's diagnostics.
    A pre-existing ``dst`` is never deleted or overwritten
    (the argv is -n, as before): the first attempt's failure
    then raises immediately instead of retrying into it.

    ``duplicate_check=True`` (opt-in, default off) folds a
    freezedetect estimate into the conversion decode and
    records it as diagnostics["duplicate_qa"]; it is not
    equivalent to the take-QA duplicate gate (see
    parse_freezedetect), so callers must not skip that gate
    on it until calibrated."""
    import subprocess as _sp
    from pathlib import Path as _Path
    if encoder not in ("auto", "nvenc", "cpu", "libx264"):
        raise ValueError(f"変換エンコーダ指定が不正です: {encoder!r}")
    run = runner or _sp.run
    dst_path = _Path(dst)
    existed_before = dst_path.exists()
    started = time.monotonic()
    attempts = []
    record = {"encoder": None, "nvenc_profile": None,
              "cq": None, "gpu_decode": False,
              "convert_seconds": 0.0, "attempts": attempts,
              "retime": bool(retime),
              "convert_source": str(src),
              "convert_destination": str(dst)}
    plan = []  # (encoder name, encode_args|None, gpu_decode)
    if encoder in ("auto", "nvenc"):
        nvenc = None
        try:
            from . import media as _media
            nvenc = _media.nvenc_cq_encode_args(
                ffmpeg, CONVERT_NVENC_CQ)
            if nvenc is None:
                _ok, reason = _media.probe_nvenc(ffmpeg)
                record["nvenc_unavailable_reason"] = reason
        except Exception as exc:  # probe/import must not kill a take
            record["nvenc_unavailable_reason"] = str(exc)
        if nvenc is not None:
            record["nvenc_profile"] = nvenc["profile_name"]
            record["cq"] = nvenc["cq"]
            plan.append(("h264_nvenc", nvenc["args"], True))
            plan.append(("h264_nvenc", nvenc["args"], False))
    plan.append(("libx264", None, False))
    last_error = ""
    for name, encode_args, gpu_decode in plan:
        attempt_started = time.monotonic()
        proc = run(convert_args(
                       ffmpeg, src, dst, retime=retime,
                       encode_args=encode_args,
                       gpu_decode=gpu_decode,
                       duplicate_check=duplicate_check),
                   capture_output=True, text=True, timeout=1200)
        seconds = round(time.monotonic() - attempt_started, 3)
        ok = not proc.returncode and dst_path.is_file() \
            and dst_path.stat().st_size > 0
        stderr = getattr(proc, "stderr", "") or ""
        if isinstance(stderr, (bytes, bytearray)):
            stderr = bytes(stderr).decode("utf-8", "replace")
        attempts.append({"encoder": name,
                         "gpu_decode": bool(gpu_decode),
                         "seconds": seconds, "ok": bool(ok),
                         "error": "" if ok else stderr[-300:]})
        if ok:
            record.update(
                encoder=name, gpu_decode=bool(gpu_decode),
                convert_seconds=round(
                    time.monotonic() - started, 3))
            if duplicate_check:
                record["duplicate_qa"] = parse_freezedetect(
                    stderr)
            if diagnostics is not None:
                diagnostics.update(record)
            return str(dst)
        last_error = stderr[-300:]
        if existed_before:
            # -n refused the pre-existing file; it is not ours
            # to delete, and retrying would refuse identically.
            break
        try:
            dst_path.unlink()
        except OSError:
            pass
    record["convert_seconds"] = round(
        time.monotonic() - started, 3)
    if diagnostics is not None:
        diagnostics.update(record)
    raise GameRecordingError(
        "ゲーム側録画のMP4変換に失敗しました: " + last_error,
        diagnostics=record)


#: fix66 auto-diagnostic conditions: same scene, one variable
#: at a time from the official baseline (P0).  Each entry is
#: (condition name, experiment env overrides).
# fix67: conditions maintained exactly as measured on PC
# (official/enforce=true baseline etc.), so env overrides
# are explicit now that the production default flipped to
# enforce=false.
RECORDING_DIAGNOSTIC_CONDITIONS = (
    ("variant_a_no_fps_lossless_off",
     {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE": "0",
      "MONTAGE_RECORDING_NO_FPS": "1",
      "MONTAGE_RECORDING_LOSSLESS": "0"}),
    ("variant_b_fps60_lossless_off",
     {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE": "0",
      "MONTAGE_RECORDING_FPS": "60",
      "MONTAGE_RECORDING_LOSSLESS": "0"}),
    ("variant_c_current_lossless_on",
     {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE": "0",
      "MONTAGE_RECORDING_FPS": "60",
      "MONTAGE_RECORDING_LOSSLESS": "1"}),
)


def run_recording_diagnostics(api, output_dir, start, end, *,
                              sequence=None, progress=None,
                              stop=None, ffmpeg=None,
                              ffprobe=None, conditions=None,
                              max_seconds=6.0, env=None,
                              timeout=None) -> dict:
    """Auto-diagnostic mode: film one scene under each condition.

    Desktop/GUI entry point (fix66, Aimin runs it once):
    records a short clip of the same [start, end] match-time
    window (clamped to ``max_seconds``) for every condition
    in RECORDING_DIAGNOSTIC_CONDITIONS -- official baseline,
    +replaySpeed, enforceFrameRate=false, fps=144 -- with
    the sequence POSTed in bulk once per clip when given,
    play() before each recording (official procedure), and
    writes recording-diagnostics.json into ``output_dir``.

    Production filming is untouched: this only runs when
    called, and each condition's experiment env is local to
    its clip.  A failed condition is recorded and the next
    condition still runs.  Returns the report dict:
    {recording_method, window, conditions: [{name, label,
    status, output, duration_ratio, diagnosis,
    playback_slope, frame_intervals, duplicate_qa, error}],
    json_path, summary_ja}.  ``ffmpeg``/``ffprobe`` are
    optional; without ffprobe the probe fields are None
    (recorded, never guessed)."""
    import json as _json
    from pathlib import Path as _Path
    progress = progress or (lambda _s: None)
    start = _finite(start, "startTime")
    end = _finite(end, "endTime")
    if start < 0 or end <= start:
        raise ValueError(f"診断区間が不正です: {start}..{end}")
    if max_seconds and end - start > max_seconds:
        end = start + float(max_seconds)
    out_dir = _Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    base_env = dict(os.environ if env is None else env)
    base_env["MONTAGE_GAME_RECORDING"] = "1"
    # The diagnostic itself must not inherit a stray
    # experiment setting: baseline means baseline.
    for key in ("MONTAGE_RECORDING_FPS",
                "MONTAGE_RECORDING_ENFORCE_FRAME_RATE",
                "MONTAGE_RECORDING_SEND_REPLAY_SPEED",
                "MONTAGE_RECORDING_NO_PLAY",
                "MONTAGE_RECORDING_NO_FPS",
                "MONTAGE_RECORDING_LOSSLESS"):
        base_env.pop(key, None)
    if ffmpeg is None or ffprobe is None:
        # fix67: desktop caller passed neither, so probe
        # evidence never reached the JSON.  Resolve here.
        try:
            from . import media as _media
            _ff, _fp = _media.tools(prefer_nvenc=False)
            ffmpeg = ffmpeg or _ff
            ffprobe = ffprobe or _fp
        except Exception:
            pass
    chosen = list(conditions or RECORDING_DIAGNOSTIC_CONDITIONS)
    results = []
    for name, overrides in chosen:
        if stop is not None and stop.is_set():
            results.append({"name": name, "status": "cancelled"})
            continue
        cond_env = {**base_env, **dict(overrides)}
        experiment = recording_experiment(cond_env)
        clip = out_dir / f"diagnostic-{name}.webm"
        entry = {"name": name, "label": experiment["label"],
                 "recording_experiment": experiment,
                 "output": str(clip), "status": "failed",
                 "error": None, "probe": None,
                 "duration": None, "nb_frames": None,
                 "duration_ratio": None, "diagnosis": None,
                 "frame_intervals": None,
                 "duplicate_qa": None, "duplicate_ratio": None}
        progress(f"自動診断：{name}（{experiment['label']}）"
                 "を撮影します")
        try:
            if sequence:
                from .sequence_capture import post_sequence
                post_sequence(api, sequence)
            seek = getattr(api, "seek", None)
            if callable(seek):
                seek(start)
            diag = record_game_take(
                api, str(clip), start, end, stop=stop,
                progress=progress, timeout=timeout, env=cond_env)
            entry["playback_slope"] = diag.get("playback_slope")
            entry["request"] = diag.get("request")
            entry["status"] = "recorded"
        except Exception as exc:
            entry["error"] = str(exc)
            diag = getattr(exc, "diagnostics", None) or {}
            entry["playback_slope"] = diag.get("playback_slope")
            entry["request"] = diag.get("request")
        finally:
            if sequence:
                try:
                    from .sequence_capture import clear_sequence
                    clear_sequence(api)
                except Exception:
                    pass
        # Probe whatever file exists, pass or fail: the
        # duration ratio is the diagnostic evidence.
        if ffprobe and clip.is_file() and clip.stat().st_size > 0:
            try:
                evidence = probe_game_recording(
                    clip, ffprobe,
                    expected_seconds=end - start,
                    fps=experiment["fps"] or 60,
                    measure_frame_intervals=True)
                entry["probe"] = evidence
                entry["status"] = "probe_passed"
            except GameRecordingProbeError as exc:
                entry["probe"] = exc.evidence
                if entry["status"] == "recorded":
                    entry["status"] = "probe_failed"
                    entry["error"] = str(exc)
            except Exception as exc:
                entry["probe"] = None
                entry["probe_error"] = str(exc)
            probe = entry.get("probe") or {}
            entry["duration"] = probe.get("duration")
            entry["nb_frames"] = probe.get(
                "nb_frames", probe.get("frames"))
            entry["duration_ratio"] = probe.get("duration_ratio")
            entry["diagnosis"] = probe.get(
                "duration_ratio_diagnosis")
            entry["frame_intervals"] = probe.get(
                "frame_intervals")
            verdict = probe_verdict(probe)
            entry["effective_fps"] = verdict["effective_fps"]
            entry["probe_passed"] = verdict["passed"]
            entry["preferred"] = verdict["preferred"]
        if ffmpeg and clip.is_file() and clip.stat().st_size > 0:
            try:
                from .camera_diagnostics import (
                    measure_duplicate_ratio)
                entry["duplicate_qa"] = measure_duplicate_ratio(
                    clip, ffmpeg)
                entry["duplicate_ratio"] = (
                    entry["duplicate_qa"] or {}).get(
                        "duplicate_ratio")
            except Exception:
                entry["duplicate_qa"] = None
        ratio = entry.get("duration_ratio")
        progress(
            f"自動診断：{name} 結果 {entry['status']}"
            + (f"（長さ比{ratio:.2f}倍）"
               if isinstance(ratio, (int, float)) else ""))
        results.append(entry)
    passed = [r["name"] for r in results
              if r["status"] == "probe_passed"]
    passing = [r for r in results if r.get("probe_passed")]
    best = (max(passing,
                key=lambda r: r.get("effective_fps") or 0)
            if passing else None)
    report = {
        "schema": "AC_MONTAGE_RECORDING_DIAGNOSTICS_V1",
        "recording_method": RECORDING_METHOD,
        "window": {"start": start, "end": end,
                   "seconds": round(end - start, 3)},
        "conditions": results,
        "probe_passed_conditions": passed,
        "best_variant": (best["name"] if best else None),
        "summary_ja": (
            "録画バリアントA/B/Cの比較です。合格は長さ比"
            "1.00±0.02かつ実効30fps以上（50fps以上が望ましい）。"
            f"probe合格：{passed or 'なし'}。"
            + (f"最良：{best['name']}"
               f"（実効{best.get('effective_fps')}fps）。"
               if best else "")
            + "条件ごとの長さ比・実効fps・playback slope・"
              "フレーム間隔・重複率を比較してください。"),
    }
    json_path = out_dir / "recording-diagnostics.json"
    json_path.write_text(
        _json.dumps(report, ensure_ascii=False, indent=2,
                    default=str) + "\n", encoding="utf-8")
    report["json_path"] = str(json_path)
    progress(f"自動診断の結果を保存しました：{json_path}")
    return report
