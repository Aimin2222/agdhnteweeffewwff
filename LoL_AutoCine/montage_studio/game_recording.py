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
                            codec="webm", enforce_frame_rate=True,
                            replay_speed=1.0, lossless=True) -> dict:
    """Validated /replay/recording POST body (recording=True).

    Field names follow the recording schema (path, codec,
    startTime, endTime, width, height, framesPerSecond,
    enforceFrameRate, replaySpeed).  Raises ValueError on any
    out-of-range value instead of sending a guess to the
    client."""
    path = normalize_recording_path(path)
    start = _finite(start, "startTime")
    end = _finite(end, "endTime")
    if start < 0 or end <= start:
        raise ValueError(f"録画区間が不正です: {start}..{end}")
    if codec not in _CODECS:
        raise ValueError(
            f"codec が不正です: {codec!r}（{sorted(_CODECS)}）")
    fps = _finite(fps, "framesPerSecond")
    if not 1 <= fps <= 240:
        raise ValueError(f"framesPerSecond が範囲外です: {fps}")
    for what, value in (("width", width), ("height", height)):
        if not isinstance(value, int) or isinstance(value, bool) \
                or not 16 <= value <= 7680:
            raise ValueError(f"{what} が不正です: {value!r}")
    replay_speed = _finite(replay_speed, "replaySpeed")
    if not 0.05 <= replay_speed <= 8.0:
        raise ValueError(f"replaySpeed が範囲外です: {replay_speed}")
    return {
        "recording": True,
        "path": path,
        "codec": codec,
        "startTime": start,
        "endTime": end,
        "width": width,
        "height": height,
        "framesPerSecond": fps,
        "enforceFrameRate": bool(enforce_frame_rate),
        "replaySpeed": replay_speed,
        # fix53: schema field (LeagueDirector/lolnam); 1080p
        # clean output is the point of game-side recording.
        "lossless": bool(lossless),
    }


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
    if fps is None:
        check("fps", None, "60±1", None, 2.0)
    else:
        check("fps", fps, "60±1", abs(fps - 60) <= 1.0, 2.0)
    if frames is None or not expected_frames:
        check("frames", frames, "expected±2%", None, 2.0)
    else:
        check("frames", frames,
              f"{expected_frames:.0f}±2%",
              abs(frames - expected_frames)
              <= max(12, expected_frames * 0.02), 2.0)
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

    def __init__(self, api, env=None):
        self.api = api
        self.enabled = game_recording_enabled(env)
        self.started = False
        self._previous = None
        self.diagnostics = {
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
        try:
            self.api.post("/replay/recording", request)
        except Exception as exc:
            self.diagnostics.update(
                status="disabled",
                reason=f"ゲーム側録画の開始失敗のため無効化: {exc}")
            return False
        self.started = True
        self.diagnostics.update(status="recording", reason="",
                                request=dict(request))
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
                completion_basis=basis)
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
                         runner=None):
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
    base = {"expected_seconds": expected,
            "expected_frames": want_frames,
            "expected_fps": fps,
            "expected_width": width, "expected_height": height,
            "path": str(path)}

    def _probe(count):
        entries = ("stream=codec_name,width,height,"
                   "avg_frame_rate,nb_frames"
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
                "width": w, "height": h, "fps": rate,
                "codec": stream.get("codec_name"),
                "duration_ratio": (duration / expected
                                   if expected else None),
                "frame_delta": frames - want_frames,
                "frames_source": frames_source,
                "header_nb_frames": header_frames,
                "probe_seconds": round(
                    time.monotonic() - probe_started, 3),
                "duration_ratio_tolerance":
                    DURATION_RATIO_TOLERANCE,
                "duration_ratio_within_tolerance": bool(
                    expected and duration_ratio_within_tolerance(
                        duration / expected)),
                "retime_required": False}
    evidence["retime_eligible"] = retime_eligible(
        evidence, fps=fps)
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
    if abs(duration - expected) > 0.35:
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
    if abs(frames - want_frames) > max(12, want_frames * 0.02):
        raise GameRecordingProbeError(
            f"ゲーム側録画のフレーム数が違います: {frames}"
            f"（期待 約{want_frames:.0f}）。{detail}",
            evidence=evidence)
    if abs(rate - fps) > 1.0:
        raise GameRecordingProbeError(
            f"ゲーム側録画のfpsが違います: {rate}。{detail}",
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
    filters = []
    if retime:
        filters.append(f"setpts=N/({int(fps)}*TB),fps={int(fps)}")
    if duplicate_check:
        filters.append("freezedetect=n=0.002:d=0.01")
    if filters:
        args += ["-vf", ",".join(filters)]
    args += ["-r", "60", "-fps_mode", "cfr"]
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
                     env=None, **request_kwargs):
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
    session = GameRecordingSession(api, env=env)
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
