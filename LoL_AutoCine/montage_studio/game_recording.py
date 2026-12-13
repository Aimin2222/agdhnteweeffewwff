"""Game-side recording (/replay/recording) -- optional, default OFF.

fix41 investigation (lolnam recording schema + LeagueDirector):
the Replay API can record inside the game engine with
``enforceFrameRate`` (frame-stepped output, no dropped frames
from capture load), codec webm/png, start/end times and a
replay speed.  That is how lolnam/LeagueDirector export.

Why this is NOT wired as a replacement for the existing
filming yet (切り替え不可の理由, honest blockers):

* The existing backend (core/jobs.record_one_clip, PC only)
  returns a take object -- rig, cam_errors, qa_event_times,
  duration, native game-audio WAV -- and validate_take()
  refuses anything without that evidence.  Game-side
  recording returns only a media file (webm/png sequence):
  no rig evidence, no event-sync observations, and NO audio.
  The montage needs the native WAV, so a straight swap would
  lose game audio and every capture QA gate.
* ``enforceFrameRate`` recording drives playback itself
  (seek + frame-stepped advance).  Running it in parallel
  with the conventional screen-capture take would fight over
  playback timing and break the take's event sync, so it
  cannot be a sidecar either.
* Output shape (webm vs PNG sequence, exact path semantics,
  whether the directory must exist) is unverified on the real
  machine; the renderer expects h264 MP4 at 60fps.

So this module is the verified-shape building block only:
an env gate (default OFF), request validation, and a
start/stop session that restores the previous recording
state and never raises into filming.  Wiring it in needs a
PC-verified take adapter (audio capture alongside, rig/QA
evidence synthesis or a validate_take variant) -- that is a
separate, real-machine step, not something to guess here.
"""
from __future__ import annotations

import math
import os

__all__ = [
    "GAME_RECORDING_BLOCKERS_JA",
    "GameRecordingSession",
    "adapt_game_recording_take",
    "build_recording_request",
    "game_recording_enabled",
    "probe_game_recording",
    "plan_game_recording_takes",
    "convert_args",
]

_ENV_VAR = "MONTAGE_GAME_RECORDING"
_ENABLED_VALUES = frozenset({"1", "true", "on", "yes"})

#: Why the existing filming cannot simply switch to this yet.
GAME_RECORDING_BLOCKERS_JA = (
    "ゲーム側録画（/replay/recording）は既存撮影とそのまま"
    "切り替えできません：音声（LoL専用WAV）が取れず、"
    "validate_take が要求する rig／イベント同期の証拠も"
    "返らないためです。enforceFrameRate 録画は再生自体を"
    "駆動するので、画面キャプチャ撮影と並行実行もできません。"
    "実機で出力形式を確認し、音声とQA証拠の受け皿を作って"
    "から配線してください（既定OFF、環境変数 "
    "MONTAGE_GAME_RECORDING=1 で部品だけ有効化）。"
)

_CODECS = frozenset({"webm", "png"})


def game_recording_enabled(env=None) -> bool:
    """Whether game-side recording is opted in.  Default OFF.

    Only ``MONTAGE_GAME_RECORDING`` = 1/true/on/yes (case and
    surrounding space ignored) enables it; unset, empty, or
    anything else is OFF, so production filming is unchanged
    unless someone deliberately opts in on the PC."""
    source = os.environ if env is None else env
    value = source.get(_ENV_VAR)
    if value is None:
        return False
    return str(value).strip().lower() in _ENABLED_VALUES


def _finite(value, what):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what} が数値ではありません: {value!r}") \
            from None
    if not math.isfinite(number):
        raise ValueError(f"{what} が有限値ではありません: {value!r}")
    return number


def build_recording_request(path, start, end, *, fps=60,
                            width=1920, height=1080,
                            codec="webm", enforce_frame_rate=True,
                            replay_speed=1.0) -> dict:
    """Validated /replay/recording POST body (recording=True).

    Field names follow the recording schema (path, codec,
    startTime, endTime, width, height, framesPerSecond,
    enforceFrameRate, replaySpeed).  Raises ValueError on any
    out-of-range value instead of sending a guess to the
    client."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError(f"録画先パスが不正です: {path!r}")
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
    }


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
        self.diagnostics["status"] = "stopped"
        return True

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
# the env gate stays default OFF until a PC probe confirms
# probe_game_recording() accepts a real game-recorded file.
def probe_game_recording(path, ffprobe, *, expected_seconds,
                         fps=60, width=1920, height=1080):
    """ffprobe evidence for a game-recorded file, or raise.

    Returns {duration, frames, width, height, codec} when the
    file really is a full-size ~60fps video of the expected
    length (tolerance 0.35s / 2% frames); ValueError with a
    Japanese reason otherwise -- never a guessed pass."""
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
    if proc.returncode:
        raise ValueError(
            "ゲーム側録画をffprobeで読めません: "
            + (proc.stderr or "")[-300:])
    try:
        info = _json.loads(proc.stdout)
        stream = info["streams"][0]
        duration = float(info["format"]["duration"])
        frames = int(stream["nb_read_frames"])
        w, h = int(stream["width"]), int(stream["height"])
        rate = float(_Frac(stream["avg_frame_rate"]))
    except Exception as exc:
        raise ValueError(f"ゲーム側録画のprobe結果が不正です: {exc}")
    if (w, h) != (width, height):
        raise ValueError(
            f"ゲーム側録画の解像度が違います: {w}x{h}（期待 {width}x{height}）")
    if abs(duration - expected) > 0.35:
        raise ValueError(
            f"ゲーム側録画の長さが違います: {duration:.2f}秒"
            f"（期待 {expected:.2f}秒）")
    want_frames = expected * fps
    if abs(frames - want_frames) > max(12, want_frames * 0.02):
        raise ValueError(
            f"ゲーム側録画のフレーム数が違います: {frames}"
            f"（期待 約{want_frames:.0f}）")
    if abs(rate - fps) > 1.0:
        raise ValueError(f"ゲーム側録画のfpsが違います: {rate}")
    return {"duration": duration, "frames": frames,
            "width": w, "height": h, "fps": rate,
            "codec": stream.get("codec_name")}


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
    session can execute them take by take once a PC probe
    confirms the output shape.  Pure planning: sends nothing.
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


def convert_args(ffmpeg, src, dst):
    """FFmpeg argv converting a game-recorded webm to the
    h264 MP4 shape the renderer expects (60fps CFR)."""
    return [str(ffmpeg), "-hide_banner", "-v", "error",
            "-nostdin", "-n", "-protocol_whitelist",
            "file,pipe", "-i", str(src), "-an",
            "-r", "60", "-fps_mode", "cfr",
            "-c:v", "libx264", "-crf", "16",
            "-pix_fmt", "yuv420p", str(dst)]
