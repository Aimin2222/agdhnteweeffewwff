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
"""
from __future__ import annotations

import math
import os
import time

__all__ = [
    "DUPLICATE_TARGET_RATIO",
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
]

_ENV_VAR = "MONTAGE_GAME_RECORDING"
_DISABLED_VALUES = frozenset({"0", "false", "off", "no"})

#: Why the existing filming cannot simply switch to this yet.
GAME_RECORDING_BLOCKERS_JA = (
    "ゲーム側録画（/replay/recording、enforceFrameRate）は"
    "fix51で撮影の本命になりました（lolnam方式）。"
    "失敗したテイクは従来の画面キャプチャ撮影へ自動で"
    "フォールバックします。音声はゲーム側録画では取れない"
    "ため、dor.gg録画の音声を同期位置から切り出して使い、"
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


def classify_game_recording_failure(reason) -> str:
    """Stable failure category for the circuit breaker.

    Numbers differ every take (14.55s, 18.69s, ...), so the
    breaker must compare categories, not raw messages."""
    text = str(reason or "")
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
    category) resets the streak."""

    def __init__(self, threshold=3):
        self.threshold = max(1, int(threshold))
        self.consecutive = 0
        self.category = ""
        self.last_reason = ""
        self.open = False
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
        if self.consecutive >= self.threshold:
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
                "total_successes": self.total_successes}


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
    the gate verdict; ``regenerate_recommended`` is only true
    for a measured quality miss a retake could plausibly fix
    (duplicate frames), never for systematic probe failures
    (the circuit breaker owns those)."""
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
    else:
        check("duration", duration,
              f"{expected_seconds:.2f}±0.35s",
              abs(duration - expected_seconds) <= 0.35, 1.0)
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
        "regenerate_recommended": (
            not passed and "duplicate_ratio" in failures),
        "not_measured": ["occupancy", "hud_cursor_residue",
                         "beat_offset", "colour_luma_saturation",
                         "kill_visibility"],
        "basis": "measured_take_qa_only",
    }


def retime_eligible(evidence, *, fps=60) -> bool:
    """True when only timestamps stretched (fix56 rescue).

    Frame count matches expectation within +/-2% but the
    container duration is longer than expected: the client
    rendered frame-stepped at an effective ~15-18fps and
    stamped wall-clock time.  Repacking frames at 60fps
    (setpts=N/(60*TB)) restores the intended timing with the
    first frame still at t=0.  A frame count far from
    expectation is a different failure and is never rescued."""
    try:
        frames = float(evidence["frames"])
        want = float(evidence["expected_frames"])
        duration = float(evidence["duration"])
        expected = float(evidence["expected_seconds"])
    except (KeyError, TypeError, ValueError):
        return False
    if want <= 0 or expected <= 0:
        return False
    if abs(frames - want) > want * 0.02:
        return False
    return duration > expected + 0.35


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
def probe_game_recording(path, ffprobe, *, expected_seconds,
                         fps=60, width=1920, height=1080):
    """ffprobe evidence for a game-recorded file, or raise.

    Returns evidence when the file really is a full-size
    ~60fps video of the expected length (tolerance 0.35s /
    max(12, 2%) frames).  fix56: (a) every mismatch raises
    GameRecordingProbeError whose message AND ``evidence``
    carry duration/frames/fps/codec/resolution plus the
    expected values -- evidence is never discarded; (b) when
    frames match within +/-2% and only duration stretched
    long, the take is accepted with ``retime_required=True``
    so convert repacks it to 60fps from frame 0.  A frame
    count far from expectation still fails -- never a
    guessed pass."""
    import json as _json
    import subprocess as _sp
    from fractions import Fraction as _Frac
    expected = _finite(expected_seconds, "expected_seconds")
    if expected <= 0:
        raise ValueError("expected_seconds が不正です")
    proc = _sp.run(
        [str(ffprobe), "-hide_banner", "-v", "error",
         "-protocol_whitelist", "file,pipe",
         "-select_streams", "v:0", "-count_frames",
         "-show_entries",
         "stream=codec_name,width,height,avg_frame_rate,nb_read_frames",
         "-show_entries", "format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, timeout=300)
    want_frames = expected * fps
    base = {"expected_seconds": expected,
            "expected_frames": want_frames,
            "expected_fps": fps,
            "expected_width": width, "expected_height": height,
            "path": str(path)}
    if proc.returncode:
        raise GameRecordingProbeError(
            "ゲーム側録画をffprobeで読めません: "
            + (proc.stderr or "")[-300:]
            + f"（期待 {expected:.2f}秒/約{want_frames:.0f}フレーム"
              f"/{fps}fps/{width}x{height}）",
            evidence={**base, "ffprobe_returncode": proc.returncode})
    try:
        info = _json.loads(proc.stdout)
        stream = info["streams"][0]
        duration = float(info["format"]["duration"])
        frames = int(stream["nb_read_frames"])
        w, h = int(stream["width"]), int(stream["height"])
        rate = float(_Frac(stream["avg_frame_rate"]))
    except Exception as exc:
        raise GameRecordingProbeError(
            f"ゲーム側録画のprobe結果が不正です: {exc}"
            f"（期待 {expected:.2f}秒/約{want_frames:.0f}フレーム"
            f"/{fps}fps/{width}x{height}）",
            evidence=dict(base)) from exc
    evidence = {**base,
                "duration": duration, "frames": frames,
                "width": w, "height": h, "fps": rate,
                "codec": stream.get("codec_name"),
                "duration_ratio": (duration / expected
                                   if expected else None),
                "frame_delta": frames - want_frames,
                "retime_required": False}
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
    if abs(duration - expected) > 0.35:
        if retime_eligible(evidence, fps=fps):
            # fix56 rescue: frames are right, timestamps
            # stretched.  Convert repacks from frame 0.
            evidence.update(
                retime_required=True,
                retime_basis="frames_within_2pct_duration_long",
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


def convert_args(ffmpeg, src, dst, *, retime=False, fps=60):
    """FFmpeg argv converting a game-recorded webm to the
    h264 MP4 shape the renderer expects (60fps CFR).

    fix56 retime rescue: ``setpts=N/(60*TB),fps=60`` repacks
    frames whose timestamps stretched (wall-clock stamps at
    effective ~16fps) back to 60fps.  Frame N=0 lands at
    t=0, so the sync point (start frame / kill offset) is
    preserved exactly; no frames are dropped or invented
    beyond CFR rounding."""
    args = [str(ffmpeg), "-hide_banner", "-v", "error",
            "-nostdin", "-n", "-protocol_whitelist",
            "file,pipe", "-i", str(src), "-an"]
    if retime:
        args += ["-vf", f"setpts=N/({int(fps)}*TB),fps={int(fps)}"]
    return args + [
            "-r", "60", "-fps_mode", "cfr",
            # fix53: near-lossless intermediate (was CRF16);
            # segments re-encode after this, so do not spend
            # quality here.  Temporary file, size is fine.
            "-c:v", "libx264", "-preset", "veryfast",
            "-crf", "12",
            # fix56 perfect-10: tag Rec.709 explicitly.
            "-colorspace", "bt709", "-color_primaries", "bt709",
            "-color_trc", "bt709",
            "-pix_fmt", "yuv420p", str(dst)]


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


def convert_game_recording(ffmpeg, src, dst, *, runner=None,
                           retime=False):
    """Convert a game-recorded webm to renderer MP4, or raise.

    ``retime=True`` is the fix56 rescue for stretched
    timestamps (see convert_args)."""
    import subprocess as _sp
    from pathlib import Path as _Path
    run = runner or _sp.run
    proc = run(convert_args(ffmpeg, src, dst, retime=retime),
               capture_output=True, text=True, timeout=1200)
    dst_path = _Path(dst)
    if proc.returncode or not dst_path.is_file() or \
            dst_path.stat().st_size <= 0:
        raise GameRecordingError(
            "ゲーム側録画のMP4変換に失敗しました: "
            + ((getattr(proc, "stderr", "") or "")[-300:]),
            diagnostics={"retime": bool(retime),
                         "convert_source": str(src),
                         "convert_destination": str(dst)})
    return str(dst)
