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

fix69 (real machine 2026-12-15 09:40): variant A measured
89 frames / 1.95s (45.6 effective fps, ratio 0.77) and B
92 frames / 2.63s (ratio 1.05) for a 2.52s request -- both
smooth enough, both discarded by the +/-2% gate, so every
take fell back to conventional filming at 35% duplicates.
The gate is now: effective fps >= 30 AND duration_ratio in
[0.70, 1.15], with a setpts retime by 1/ratio restoring the
expected duration exactly.  Ratio 1.31 (variant C) and the
old multi-x takes still fail.

fix70 (Aimin/Qwen 2026-12-15): the 本命 variant is external
capture via ddagrab (DXGI Desktop Duplication, lavfi filter,
ffmpeg 6+) + NVENC, sequence bulk, FrameCap=60 -- OBS is not
used.  Qwen's ``wasapi=loopback=1`` lavfi source does not
exist in stock ffmpeg, so game audio is recorded separately
(PyAudioWPatch WASAPI loopback, else a dshow loopback device
auto-detected, else silence with the reason recorded) and
muxed into the take WAV by the caller.  ddagrab failure
falls back to gdigrab window capture once.  The 10:04 PC
external take measured 269 frames / 50.7 effective fps /
5.30s for a 4.02s window (ratio 1.32, tail excess from the
capture -t cap) and was discarded, falling back to 31-33%
duplicate conventional filming; external takes with enough
frames are now accepted by trimming the excess tail
(offset-corrected), never by retime compression.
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
    "duration_ratio_acceptable",
    "retime_factor_for",
    "DURATION_RATIO_ACCEPT_MIN",
    "DURATION_RATIO_ACCEPT_MAX",
    "PREROLL_SECONDS",
    "POSTROLL_SECONDS",
    "preroll_window",
    "find_game_cfg",
    "apply_frame_cap_cfg",
    "restore_game_cfg",
    "external_capture_args",
    "record_external_capture",
    "EXTERNAL_TRIM_RATIO_MAX",
    "trim_acceptable",
    "parse_dshow_audio_devices",
    "choose_game_audio_device",
    "start_game_audio_capture",
    "extract_audio_segment",
    "DEFAULT_CAPTURE_WINDOW_TITLE",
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
    "0.70〜1.15倍で実効30fps以上のテイクは、setptsの"
    "retimeで期待尺に合わせて使います（fix69）。その外"
    "（実測4.0〜4.5倍等）は破棄して従来方式へ切り替え"
    "ます。音声はゲーム側"
    "録画では取れないため、dor.gg録画の音声を同期位置から"
    "切り出して使い、"
    "取れない場合は無音WAVで補います（記録に明示）。"
    "出力形式（webmのパス意味論・完了通知の形）は実機未検証"
    "です。probeで実測できたテイクだけを合格とし、"
    "推測では合格にしません。無効化は環境変数 "
    "MONTAGE_GAME_RECORDING=0。"
)

# fix69 Gemini: h264 preferred (hardware encode load far
# below VP9); official schema lists webm/png, so session
# start falls back to webm when the h264 POST is refused.
_CODECS = frozenset({"webm", "png", "h264"})

#: fix66 recording method name, recorded in every diagnostic
#: (never in the POST body).  The request procedure is
#: replaceable as one unit: build_recording_request() builds
#: the body and GameRecordingSession.start() performs the
#: official LeagueDirector sequence (playback.play() first,
#: then POST /replay/recording).  Bump this name whenever
#: the procedure changes so PC logs prove which method ran.
RECORDING_METHOD = "leaguedirector_official_v7_ddagrab_main"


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
    # fix69 Gemini: lossless=false fixed (lossless VP9 encode
    # starved rendering to 12.4 effective fps at 09:22).
    lossless = False
    width = height = None
    codec = "h264"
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
            .lower() in ("1", "true", "on", "yes"):
        lossless = True
    for key in ("WIDTH", "HEIGHT"):
        raw = source.get(f"MONTAGE_RECORDING_{key}")
        if raw:
            try:
                value = int(raw)
            except (TypeError, ValueError):
                continue
            if 16 <= value <= 7680:
                if key == "WIDTH":
                    width = value
                else:
                    height = value
    frame_cap = str(
        source.get("MONTAGE_RECORDING_FRAME_CAP") or ""
    ).strip().lower() in ("1", "true", "on", "yes")
    external_capture = str(
        source.get("MONTAGE_RECORDING_EXTERNAL_CAPTURE") or ""
    ).strip().lower() in ("1", "true", "on", "yes")
    raw_codec = source.get("MONTAGE_RECORDING_CODEC")
    if raw_codec and str(raw_codec).strip().lower() in _CODECS:
        codec = str(raw_codec).strip().lower()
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
    if lossless:
        changes.append("lossless=true")
    if width or height:
        changes.append(f"{width}x{height}")
    if codec != "h264":
        changes.append(f"codec={codec}")
    if frame_cap:
        changes.append("FrameCap60+VSyncOff")
    if external_capture:
        changes.append("external-capture")
    if enforce:
        changes.append("enforceFrameRate=true")
    if send_speed is not None:
        changes.append(f"+replaySpeed={send_speed:g}")
    if not play:
        changes.append("-play")
    return {
        "fps": fps, "enforce_frame_rate": enforce,
        "lossless": lossless, "width": width,
        "height": height, "codec": codec,
        "send_replay_speed": send_speed,
        "expected_ratio": (1.0 / send_speed
                           if send_speed else 1.0),
        "frame_cap": frame_cap,
        "external_capture": external_capture,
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

#: fix69 accept band for duration_ratio (measured/expected).
#: Inside it a take with effective fps >= 30 is accepted and
#: retimed by 1/ratio to the expected duration; outside it
#: (variant C measured 1.31, old takes 4.0-5.22) the take is
#: still discarded.
DURATION_RATIO_ACCEPT_MIN = 0.70
DURATION_RATIO_ACCEPT_MAX = 1.15


def duration_ratio_acceptable(ratio) -> bool:
    """True when ``ratio`` is in the fix69 accept band."""
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return False
    return math.isfinite(value) and \
        DURATION_RATIO_ACCEPT_MIN - 1e-9 <= value \
        <= DURATION_RATIO_ACCEPT_MAX + 1e-9


#: fix70 external-capture trim acceptance: a take longer
#: than the window (10:04 PC: ratio 1.32, 269 frames,
#: 50.7 effective fps) is tail excess, not a stretched
#: take -- trimming the excess (offset-corrected) keeps
#: real frames at native spacing.  Bounded so a genuinely
#: multi-x take still fails; frame sufficiency is checked
#: separately (enough frames for the window at >=30fps).
EXTERNAL_TRIM_RATIO_MAX = 1.60


def trim_acceptable(ratio, frames, expected_seconds) -> bool:
    """True when an over-long external take may be trimmed.

    Ratio in (accept band max, EXTERNAL_TRIM_RATIO_MAX],
    effective fps >= MIN_EFFECTIVE_FPS, and at least
    MIN_EFFECTIVE_FPS frames per expected second (the
    trimmed window is fully covered by real frames)."""
    try:
        value = float(ratio)
        count = float(frames)
        expected = float(expected_seconds)
        duration = value * expected
    except (TypeError, ValueError):
        return False
    if not all(math.isfinite(v)
               for v in (value, count, expected, duration)):
        return False
    if expected <= 0 or duration <= 0 or count <= 0:
        return False
    return (DURATION_RATIO_ACCEPT_MAX < value
            <= EXTERNAL_TRIM_RATIO_MAX + 1e-9
            and count / duration >= MIN_EFFECTIVE_FPS
            and count >= MIN_EFFECTIVE_FPS * expected)


def retime_factor_for(ratio, expected_ratio=1.0):
    """setpts multiplier restoring expected duration, or None.

    Measured duration * factor == expected duration, so
    factor = 1/ratio (A: 1/0.77 stretches 1.95s to 2.52s;
    B: 1/1.05 compresses 2.63s to 2.52s).  Variant E records
    at 0.5x replay speed, so its raw ratio is ~2.0 and
    ``expected_ratio=2.0`` normalizes the accept check while
    the factor stays 1/raw (~0.5, back to 1x).  None when
    the normalized ratio is outside the accept band --
    never retime a discarded take."""
    try:
        raw = float(ratio)
        expected = float(expected_ratio)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(raw) or not math.isfinite(expected) \
            or raw <= 0 or expected <= 0:
        return None
    if not duration_ratio_acceptable(raw / expected):
        return None
    return 1.0 / raw


#: fix69 Gemini: record 0.75s before/after the shot window
#: and trim after retime, so start/end instability lands in
#: the discarded roll instead of the shot.
PREROLL_SECONDS = 0.75
POSTROLL_SECONDS = 0.75


def preroll_window(start, end, *, preroll=PREROLL_SECONDS,
                   postroll=POSTROLL_SECONDS):
    """(record_start, record_end, pre, post) for a shot.

    Pre-roll clamps at match time 0; the returned ``pre`` is
    the actual roll to trim from the retimed take."""
    start = float(start); end = float(end)
    record_start = max(0.0, start - float(preroll))
    record_end = end + float(postroll)
    return (record_start, record_end,
            start - record_start, record_end - end)

RECORDING_VARIANTS = (
    # 本命 (Aimin/Qwen fix70): Replay API is camera control
    # only (sequence bulk POST, no per-frame camera sends);
    # filming is external FFmpeg ddagrab (DXGI Desktop
    # Duplication, GPU-direct) + NVENC with game.cfg
    # FrameCap=60 / WaitForVerticalSync=0, game audio
    # recorded separately (WASAPI loopback).  No OBS.
    # ddagrab failure falls back to gdigrab once.
    {"name": "variant_main_external_capture_framecap",
     "label": "本命:外部FFmpegキャプチャ(ddagrab+NVENC"
              "+ゲーム音)+sequence一括+FrameCap60",
     "fps": 60.0, "enforce_frame_rate": False,
     "lossless": False, "width": None, "height": None,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0, "frame_cap": True,
     "external_capture": True,
     "capture_backend": "ddagrab", "game_audio": True},
    {"name": "variant_a_no_fps_lossless_off",
     "label": "A:no-framesPerSecond+enforce=false+lossless=false",
     "fps": None, "enforce_frame_rate": False,
     "lossless": False, "width": None, "height": None,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0},
    {"name": "variant_b_fps60_lossless_off",
     "label": "B:fps60+enforce=false+lossless=false",
     "fps": 60.0, "enforce_frame_rate": False,
     "lossless": False, "width": None, "height": None,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0},
    # Gemini lossless=false fixed: old C (lossless=true)
    # becomes a 30fps-target variant instead of a control
    # already measured at 12.4 effective fps.
    {"name": "variant_c_fps30_lossless_off",
     "label": "C:fps30+enforce=false+lossless=false",
     "fps": 30.0, "enforce_frame_rate": False,
     "lossless": False, "width": None, "height": None,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0},
    # D: 720p under A conditions (Qwen: 900p or below) --
    # quarter pixels, far less render/encode load; convert
    # upscales to 1920x1080.
    {"name": "variant_d_720p_no_fps_lossless_off",
     "label": "D:720p+no-framesPerSecond+enforce=false"
              "+lossless=false",
     "fps": None, "enforce_frame_rate": False,
     "lossless": False, "width": 1280, "height": 720,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0},
    # F (Qwen): A conditions + engine-side FrameCap=60 and
    # WaitForVerticalSync=0 in game.cfg (backed up before
    # recording, restored after).
    {"name": "variant_f_framecap60_lossless_off",
     "label": "F:FrameCap60+VSyncOff+no-framesPerSecond"
              "+enforce=false+lossless=false",
     "fps": None, "enforce_frame_rate": False,
     "lossless": False, "width": None, "height": None,
     "codec": "h264", "send_replay_speed": None,
     "expected_ratio": 1.0, "frame_cap": True},
)


def variant_experiment(variant) -> dict:
    """Experiment-shaped config dict for one variant."""
    return {"fps": variant.get("fps"),
            "enforce_frame_rate": bool(
                variant.get("enforce_frame_rate", False)),
            "lossless": bool(variant.get("lossless", False)),
            "width": variant.get("width"),
            "height": variant.get("height"),
            "codec": variant.get("codec") or "h264",
            "send_replay_speed":
                variant.get("send_replay_speed"),
            "expected_ratio":
                variant.get("expected_ratio") or 1.0,
            "frame_cap": bool(variant.get("frame_cap")),
            "external_capture": bool(
                variant.get("external_capture")),
            "capture_backend":
                variant.get("capture_backend"),
            "game_audio": bool(variant.get("game_audio")),
            "play_before_recording": True,
            "variant": variant.get("name"),
            "label": variant.get("label")
                     or variant.get("name")}


def probe_verdict(evidence) -> dict:
    """Pass/preferred verdict from probe evidence (pure).

    fix69 pass = normalized duration_ratio in [0.70, 1.15]
    AND effective fps >= 30; the take is retimed by
    1/raw_ratio to the expected duration (variant E raw
    ratio ~2.0 at 0.5x speed, normalized ~1.0).  Preferred
    = pass with effective fps >= 50 (best selection is
    highest effective fps).  Missing measurements never
    pass."""
    ev = evidence if isinstance(evidence, dict) else {}
    try:
        eff = float(ev.get("effective_fps"))
    except (TypeError, ValueError):
        eff = None
    ratio = ev.get("duration_ratio")
    expected_ratio = ev.get("expected_ratio") or 1.0
    normalized = ev.get("duration_ratio_normalized")
    if normalized is None and ratio is not None:
        try:
            normalized = float(ratio) / float(expected_ratio)
        except (TypeError, ValueError, ZeroDivisionError):
            normalized = None
    # fix70: an over-long external take accepted by tail
    # trim (probe sets trim_accepted) passes with factor
    # 1.0 -- no retime compression, excess is cut.
    trim_accepted = bool(ev.get("trim_accepted")) and bool(
        eff is not None and math.isfinite(eff)
        and eff >= MIN_EFFECTIVE_FPS)
    passed = bool(
        eff is not None and math.isfinite(eff)
        and eff >= MIN_EFFECTIVE_FPS
        and (duration_ratio_acceptable(normalized)
             or trim_accepted))
    factor = (1.0 if trim_accepted and passed else
              retime_factor_for(ratio, expected_ratio)
              if passed else None)
    return {"passed": passed,
            "preferred": bool(
                passed and eff >= PREFERRED_EFFECTIVE_FPS),
            "effective_fps": eff,
            "duration_ratio": ratio,
            "duration_ratio_normalized": normalized,
            "expected_ratio": expected_ratio,
            "trim_accepted": trim_accepted,
            "retime_factor": factor,
            "retime_required": bool(
                passed and not trim_accepted
                and (float(expected_ratio) != 1.0
                     or not duration_ratio_within_tolerance(
                         normalized)))}


def external_capture_allowed(env=None):
    """fix72 (Qwen/Aimin): external screen capture can show
    the desktop when not fullscreen, so it is opt-in only."""
    import os as _os
    src=_os.environ if env is None else env
    return str(src.get("MONTAGE_ALLOW_EXTERNAL_CAPTURE","0"))=="1"


def recording_variants(env=None):
    if external_capture_allowed(env):
        return RECORDING_VARIANTS
    return tuple(v for v in RECORDING_VARIANTS
                 if not v.get("external_capture"))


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
                         (variants or recording_variants())]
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
                 "duration_ratio_normalized":
                     verdict["duration_ratio_normalized"],
                 "expected_ratio": verdict["expected_ratio"],
                 "retime_factor": verdict["retime_factor"],
                 "retime_required":
                     verdict["retime_required"],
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
                    PREFERRED_EFFECTIVE_FPS,
                "duration_ratio_accept_min":
                    DURATION_RATIO_ACCEPT_MIN,
                "duration_ratio_accept_max":
                    DURATION_RATIO_ACCEPT_MAX}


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

#: fix64 exactness band: inside 1.0 +/- this no retime is
#: needed.  fix69 widened acceptance to
#: [DURATION_RATIO_ACCEPT_MIN, DURATION_RATIO_ACCEPT_MAX]
#: with a setpts retime; outside that the take is discarded
#: (never a multi-x compression).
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
                            width=None, height=None,
                            codec="h264",
                            enforce_frame_rate=False,
                            replay_speed=1.0, lossless=False,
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
        if value is not None and (
                not isinstance(value, int)
                or isinstance(value, bool)
                or not 16 <= value <= 7680):
            raise ValueError(f"{what} が不正です: {value!r}")
    replay_speed = _finite(replay_speed, "replaySpeed")
    if not 0.05 <= replay_speed <= 8.0:
        raise ValueError(f"replaySpeed が範囲外です: {replay_speed}")
    # replay_speed validated above, deliberately not sent
    # (official LeagueDirector parity, fix66);
    # send_replay_speed is the experiment opt-in (variant E
    # 0.5x).  width/height are sent only when explicit
    # (variant D 720p); default sends neither, as official.
    del replay_speed
    body = {
        "recording": True,
        "codec": codec,
        "startTime": start,
        "endTime": end,
        "enforceFrameRate": bool(enforce_frame_rate),
        "lossless": bool(lossless),
        "path": path,
    }
    if width is not None:
        body["width"] = width
    if height is not None:
        body["height"] = height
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
        # fix69 variant E: raw ratio ~2.0 is expected at 0.5x
        # speed; classification uses the normalized ratio.
        ratio = probe.get("duration_ratio_normalized")
        if ratio is None:
            ratio = probe.get("duration_ratio")
            expected_ratio = probe.get("expected_ratio")
            if ratio is not None and expected_ratio:
                try:
                    ratio = float(ratio) / float(expected_ratio)
                except (TypeError, ValueError,
                        ZeroDivisionError):
                    pass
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
    fix64: a duration_ratio outside the accept band
    (fix69: [0.70, 1.15]) is its own category
    (``duration_ratio_mismatch``) -- deterministic for the
    session, so the breaker opens on the first one.  It is
    recognised from the probe evidence when present, not
    only from the message wording."""
    ratio = _evidence_duration_ratio(reason)
    if ratio is not None and not \
            duration_ratio_acceptable(ratio):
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
    outside the fix69 accept band [0.70, 1.15], measured
    4.0-4.5x on the PC) open the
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
                              retime_applied=False,
                              expected_ratio=1.0) -> dict:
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
        check("duration_ratio", None, "0.70-1.15(retime)",
              None, 2.0)
    else:
        # fix69: inside the accept band the retime restores
        # the expected duration, so both checks use the band.
        # A 4x take must still score as failed here too.
        ratio = (duration / expected_seconds
                 / (expected_ratio or 1.0))
        check("duration", duration,
              f"{expected_seconds:.2f}x0.70-1.15(retime)",
              duration_ratio_acceptable(ratio), 1.0)
        check("duration_ratio", round(ratio, 4),
              "0.70-1.15(retime)",
              duration_ratio_acceptable(ratio), 2.0)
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
    """True when a setpts retime may restore expected duration.

    fix69: duration_ratio in [0.70, 1.15] AND effective fps
    (frames/duration) >= 30, and a retime is actually needed
    (ratio outside 1.0 +/- 2%, or a long take whose absolute
    error exceeds 0.35s).  Variant A (89f/1.95s, ratio 0.77,
    45.6fps) and B (92f/2.63s, ratio 1.05) are eligible;
    variant C (ratio 1.31) and the old 4.0-5.22x takes never
    are -- probe_game_recording() discards those and the
    caller falls back to conventional filming.  Frame count
    vs the 60fps plan is NOT checked: native-rate variants
    legitimately carry fewer frames."""
    try:
        frames = float(evidence["frames"])
        duration = float(evidence["duration"])
        expected = float(evidence["expected_seconds"])
    except (KeyError, TypeError, ValueError):
        return False
    if duration <= 0 or expected <= 0 or frames <= 0:
        return False
    if not all(math.isfinite(v)
               for v in (frames, duration, expected)):
        return False
    ratio = duration / expected
    try:
        expected_ratio = float(
            evidence.get("expected_ratio") or 1.0)
    except (TypeError, ValueError):
        return False
    normalized = ratio / expected_ratio
    if not duration_ratio_acceptable(normalized):
        return False
    if frames / duration < MIN_EFFECTIVE_FPS:
        return False
    return (expected_ratio != 1.0
            or not duration_ratio_within_tolerance(normalized)
            or abs(duration - expected) > 0.35)

def find_game_cfg(env=None):
    """Path to game.cfg, or None (fix69 Qwen FrameCap).

    MONTAGE_GAME_CFG overrides; otherwise the standard
    install location.  Existence is required -- never guess
    a path to write."""
    from pathlib import Path as _Path
    source = os.environ if env is None else env
    override = source.get("MONTAGE_GAME_CFG")
    candidates = ([override] if override else []) + [
        r"C:\Riot Games\League of Legends\Config\game.cfg"]
    for candidate in candidates:
        if candidate and _Path(candidate).is_file():
            return str(candidate)
    return None


def apply_frame_cap_cfg(path, *, frame_cap=60):
    """Set FrameCap/WaitForVerticalSync in game.cfg [General].

    Returns the original file bytes for exact restore.
    Other lines/sections are preserved verbatim.  Raises
    OSError on read/write failure (caller fails the
    variant, never films with a half-written cfg)."""
    from pathlib import Path as _Path
    cfg = _Path(path)
    original = cfg.read_bytes()
    text = original.decode("utf-8", "replace")
    lines = text.splitlines()
    wanted = {"framecap": f"FrameCap={int(frame_cap)}",
              "waitforverticalsync": "WaitForVerticalSync=0"}
    out = []
    in_general = False
    general_at = None
    seen = set()
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_general = stripped.lower() == "[general]"
            if in_general:
                general_at = len(out)
            out.append(line)
            continue
        if in_general and "=" in stripped:
            key = stripped.split("=", 1)[0].strip().lower()
            if key in wanted:
                out.append(wanted[key])
                seen.add(key)
                continue
        out.append(line)
    missing = [wanted[k] for k in
               ("framecap", "waitforverticalsync")
               if k not in seen]
    if missing:
        if general_at is None:
            out += ["[General]"] + missing
        else:
            out[general_at + 1:general_at + 1] = missing
    cfg.write_text("\n".join(out) + "\n", encoding="utf-8")
    return original


def restore_game_cfg(path, original) -> bool:
    """Restore exact game.cfg bytes; True on success."""
    from pathlib import Path as _Path
    try:
        if original is None:
            _Path(path).unlink()
        else:
            _Path(path).write_bytes(original)
        return True
    except OSError:
        return False


#: LoL game window title for gdigrab title capture.
#: MONTAGE_CAPTURE_WINDOW_TITLE overrides.
DEFAULT_CAPTURE_WINDOW_TITLE = "League of Legends (TM) Client"


def external_capture_args(ffmpeg, dst, seconds, *,
                          window_title=None, fps=60,
                          encode_args=None,
                          backend="gdigrab",
                          output_idx=0):
    """FFmpeg external-capture argv (本命 variant, fix70).

    Replay API does camera only (sequence bulk); filming is
    external.  ``backend="ddagrab"`` (本命): DXGI Desktop
    Duplication via the lavfi ddagrab filter (ffmpeg 6+,
    GPU-direct, no CPU copy), hwdownload to system memory,
    scaled to 1920x1080.  ``backend="gdigrab"``: window
    title capture (fallback; also the pre-fix70 default so
    existing callers/tests keep their argv).  NVENC encode
    when ``encode_args`` is given, libx264 otherwise.
    Capped at ``seconds`` by -t; caller stops gracefully.
    Game audio is NOT in this argv: stock ffmpeg has no
    WASAPI loopback source (Qwen's wasapi=loopback=1 does
    not exist), so audio is recorded separately -- see
    start_game_audio_capture()."""
    args = [str(ffmpeg), "-hide_banner", "-v", "error",
            "-nostdin", "-y"]
    if backend == "ddagrab":
        args += ["-f", "lavfi", "-i",
                 f"ddagrab=output_idx={int(output_idx)}"
                 f":framerate={int(fps)}:dup_frames=0",
                 "-an", "-t", f"{float(seconds):.3f}",
                 "-vf", "hwdownload,format=bgra,"
                        "scale=1920:1080:flags=lanczos",
                 "-fps_mode", "passthrough"]
    else:
        title = window_title or DEFAULT_CAPTURE_WINDOW_TITLE
        args += ["-f", "gdigrab", "-framerate", str(int(fps)),
                 "-draw_mouse", "0",
                 "-i", f"title={title}",
                 "-an", "-t", f"{float(seconds):.3f}",
                 "-vf", "scale=1920:1080:flags=lanczos",
                 "-fps_mode", "passthrough"]
    if encode_args:
        args += [str(a) for a in encode_args]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast",
                 "-crf", "12", "-pix_fmt", "yuv420p"]
    return args + [str(dst)]


#: dshow device-name fragments that carry desktop/game
#: audio (loopback), best first.  A plain microphone is
#: never chosen -- that would record the room, not the game.
_GAME_AUDIO_DEVICE_HINTS = (
    "ステレオ ミキサー", "stereo mix",
    "デスクトップ オーディオ", "desktop audio",
    "cable output", "loopback", "what u hear",
    "仮想オーディオ", "virtual-audio", "virtual audio",
)


def parse_dshow_audio_devices(stderr_text):
    """Audio device names from `ffmpeg -list_devices` output.

    Pure parse of the dshow listing: names on lines under
    the audio section, in listing order, de-duplicated."""
    import re as _re
    devices = []
    in_audio = False
    for line in (stderr_text or "").splitlines():
        low = line.lower()
        if "directshow audio devices" in low:
            in_audio = True
            continue
        if "directshow video devices" in low:
            in_audio = False
            continue
        if not in_audio:
            continue
        match = _re.search(r'"([^"]+)"', line)
        if match and "alternative name" not in low:
            name = match.group(1).strip()
            if name and name not in devices:
                devices.append(name)
    return devices


def choose_game_audio_device(devices, override=None):
    """Pick a loopback dshow device, or None (pure).

    ``override`` (MONTAGE_GAME_AUDIO_DEVICE) wins verbatim;
    otherwise the first device matching a loopback hint in
    hint order.  No hint match -> None: never guess a
    microphone."""
    if override:
        return str(override)
    lowered = [(str(d), str(d).lower()) for d in (devices or [])]
    for hint in _GAME_AUDIO_DEVICE_HINTS:
        for name, low in lowered:
            if hint in low:
                return name
    return None


class _WasapiLoopbackRecorder:
    """PyAudioWPatch WASAPI-loopback WAV recorder (fix70).

    Records the default render endpoint (what the game
    plays) in a thread.  ``module`` is injectable for
    tests; the real import is pyaudiowpatch (optional --
    absence is a recorded fallback, never a failure)."""

    def __init__(self, dst, module):
        self.dst = str(dst)
        self._module = module
        self._pa = None
        self._stream = None
        self._thread = None
        self._stop = None
        self._frames = []
        self.channels = 2
        self.rate = 48000
        self.device_name = None

    def start(self):
        import threading as _threading
        pa = self._module.PyAudio()
        self._pa = pa
        try:
            device = pa.get_default_wasapi_loopback()
        except Exception:
            # Older PyAudioWPatch: find a loopback device.
            device = None
            wasapi = pa.get_host_api_info_by_type(
                self._module.paWASAPI)
            default_out = pa.get_device_info_by_index(
                wasapi["defaultOutputDevice"])
            for i in range(pa.get_device_count()):
                cand = pa.get_device_info_by_index(i)
                if cand.get("isLoopbackDevice") and \
                        default_out["name"] in cand["name"]:
                    device = cand
                    break
            if device is None:
                raise RuntimeError(
                    "WASAPIループバックデバイスがありません")
        self.device_name = device.get("name")
        self.channels = max(
            1, int(device.get("maxInputChannels") or 2))
        self.rate = int(device.get("defaultSampleRate")
                        or 48000)
        self._stream = pa.open(
            format=self._module.paInt16,
            channels=self.channels, rate=self.rate,
            input=True, input_device_index=device["index"],
            frames_per_buffer=1024)
        self._stop = _threading.Event()

        def _pump():
            while not self._stop.is_set():
                try:
                    data = self._stream.read(
                        1024, exception_on_overflow=False)
                except Exception:
                    break
                if data:
                    self._frames.append(data)

        self._thread = _threading.Thread(
            target=_pump, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        """Stop and write the WAV; returns byte count."""
        import wave as _wave
        if self._stop is not None:
            self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        try:
            if self._stream is not None:
                self._stream.stop_stream()
                self._stream.close()
        except Exception:
            pass
        try:
            if self._pa is not None:
                self._pa.terminate()
        except Exception:
            pass
        payload = b"".join(self._frames)
        with _wave.open(self.dst, "wb") as writer:
            writer.setnchannels(self.channels)
            writer.setsampwidth(2)
            writer.setframerate(self.rate)
            writer.writeframes(payload)
        return len(payload)


def start_game_audio_capture(ffmpeg, dst, *, env=None,
                             popen=None, runner=None,
                             audio_module=None):
    """Start separate game-audio recording; never raises.

    Order: PyAudioWPatch WASAPI loopback (no OBS, no
    virtual cable) -> dshow loopback device auto-detected
    from `ffmpeg -list_devices` -> none.  Returns a handle
    dict {source, path, device, reason, _stop} where
    ``_stop()`` finalizes the WAV and returns its byte
    count (0 when nothing was recorded).  MONTAGE_GAME_AUDIO=0
    disables; MONTAGE_GAME_AUDIO_DEVICE forces a dshow
    device name.  The caller aligns the WAV by the same
    play_offset + pre-roll trim as the video."""
    import subprocess as _sp
    from pathlib import Path as _Path
    source = os.environ if env is None else env
    handle = {"source": "none", "path": str(dst),
              "device": None, "reason": "", "_stop": None}
    if str(source.get("MONTAGE_GAME_AUDIO") or "") \
            .strip().lower() in _DISABLED_VALUES:
        handle["reason"] = "MONTAGE_GAME_AUDIO=0"
        return handle
    _Path(dst).parent.mkdir(parents=True, exist_ok=True)
    module = audio_module
    if module is None:
        try:
            import pyaudiowpatch as module
        except Exception as exc:
            handle["reason"] = (
                f"PyAudioWPatchなし（{exc}）")
            module = None
    if module is not None:
        try:
            recorder = _WasapiLoopbackRecorder(
                dst, module).start()
            handle.update(
                source="wasapi_loopback_pyaudiowpatch",
                device=recorder.device_name, reason="")
            handle["_stop"] = recorder.stop
            return handle
        except Exception as exc:
            handle["reason"] = (
                f"WASAPIループバック開始失敗（{exc}）")
    # dshow fallback: auto-detect a loopback device.
    override = source.get("MONTAGE_GAME_AUDIO_DEVICE")
    device = choose_game_audio_device([], override)
    if device is None and ffmpeg:
        try:
            proc = (runner or _sp.run)(
                [str(ffmpeg), "-hide_banner",
                 "-list_devices", "true", "-f", "dshow",
                 "-i", "dummy"],
                capture_output=True, text=True, timeout=30)
            devices = parse_dshow_audio_devices(
                (proc.stderr or "") + (proc.stdout or ""))
            device = choose_game_audio_device(devices)
            handle["dshow_devices"] = devices
        except Exception as exc:
            handle["reason"] = (
                (handle["reason"] + " / " if handle["reason"]
                 else "")
                + f"dshowデバイス列挙失敗（{exc}）")
    if device is None:
        handle["reason"] = (
            (handle["reason"] + " / " if handle["reason"]
             else "")
            + "ループバック音声デバイスが見つかりません")
        return handle
    args = [str(ffmpeg), "-hide_banner", "-v", "error",
            "-nostdin", "-y",
            "-f", "dshow", "-i", f"audio={device}",
            "-vn", "-ac", "2", "-ar", "48000",
            "-c:a", "pcm_s16le", str(dst)]
    try:
        proc = (popen or _sp.Popen)(
            args, stdin=_sp.PIPE, stdout=_sp.DEVNULL,
            stderr=_sp.PIPE)
    except Exception as exc:
        handle["reason"] = (
            (handle["reason"] + " / " if handle["reason"]
             else "") + f"dshow音声開始失敗（{exc}）")
        return handle

    def _stop_dshow():
        try:
            proc.communicate(input=b"q", timeout=15)
        except Exception:
            try:
                proc.kill()
                proc.communicate()
            except Exception:
                pass
        try:
            return _Path(dst).stat().st_size
        except OSError:
            return 0

    handle.update(source="dshow_loopback", device=device,
                  reason="")
    handle["_stop"] = _stop_dshow
    return handle


def extract_audio_segment(ffmpeg, src, dst, start, seconds, *,
                          tempo=1.0, runner=None):
    """Trim [start, start+seconds] of a WAV to dst (48kHz).

    ``tempo`` >1 speeds audio up (atempo) to follow a
    retimed video; 1.0 is a plain trim.  Raises
    GameRecordingError on failure -- the caller falls back
    to dor/silence audio and records the reason."""
    import subprocess as _sp
    filters = []
    if tempo and abs(float(tempo) - 1.0) > 1e-6:
        # atempo accepts 0.5-100 per instance in modern
        # ffmpeg; our factors are near 1.0 by construction.
        filters.append(f"atempo={float(tempo):.6f}")
    args = [str(ffmpeg), "-hide_banner", "-v", "error",
            "-nostdin", "-y",
            "-ss", f"{max(0.0, float(start)):.6f}",
            "-i", str(src),
            "-t", f"{float(seconds):.6f}", "-vn"]
    if filters:
        args += ["-af", ",".join(filters)]
    args += ["-ac", "2", "-ar", "48000",
             "-c:a", "pcm_s16le", str(dst)]
    proc = (runner or _sp.run)(
        args, capture_output=True, text=True, timeout=300)
    if proc.returncode:
        raise GameRecordingError(
            "ゲーム音の切り出しに失敗しました: "
            + (proc.stderr or "")[-300:])
    return str(dst)


def record_external_capture(api, ffmpeg, dst, start, end, *,
                            stop=None, progress=None,
                            env=None, popen=None,
                            sleep=time.sleep,
                            clock=time.monotonic,
                            startup_seconds=0.3,
                            backend="ddagrab",
                            game_audio=True,
                            audio_starter=None):
    """Film [start, end] by external FFmpeg capture (fix70).

    The caller has already POSTed the sequence in bulk
    (camera control only, no per-frame sends).  Here:
    game.cfg FrameCap=60/VSync off (backup, restored after),
    seek to ``start`` paused, start ddagrab+NVENC and the
    separate game-audio recording, play at 1x, capture the
    window length, stop gracefully, pause.  ddagrab failing
    to start (old ffmpeg / no DXGI) retries once with
    gdigrab window capture from the same seek point.
    Returns diagnostics including ``play_offset_seconds``
    (wall time from capture start to play, for trim sync),
    ``capture_backend`` actually used, and ``game_audio``
    {source, path, device, reason, bytes}.  Raises
    GameRecordingError on any failure; cfg and playback
    state are restored either way.  No OBS."""
    import subprocess as _sp
    from pathlib import Path as _Path
    progress = progress or (lambda _s: None)
    source = os.environ if env is None else env
    duration = float(end) - float(start)
    if duration <= 0:
        raise GameRecordingError(
            f"外部キャプチャ区間が不正です: {start}..{end}")
    _Path(dst).parent.mkdir(parents=True, exist_ok=True)
    backend = (source.get("MONTAGE_CAPTURE_BACKEND")
               or backend or "ddagrab").strip().lower()
    if backend not in ("ddagrab", "gdigrab"):
        backend = "ddagrab"
    diag = {"capture_method": f"external_ffmpeg_{backend}",
            "capture_backend": backend,
            "camera_control": "replay_api_sequence_bulk",
            "expected_seconds": duration,
            "output": str(dst)}
    cfg_backup = None
    cfg_path = find_game_cfg(source)
    if cfg_path:
        try:
            cfg_backup = (cfg_path,
                          apply_frame_cap_cfg(cfg_path))
            diag["frame_cap"] = {
                "applied": True, "path": cfg_path,
                "frame_cap": 60, "wait_for_vertical_sync": 0,
                "restored": False,
                "note": "client restart may be required "
                        "for cfg to take effect"}
        except OSError as exc:
            raise GameRecordingError(
                f"game.cfg書き換え失敗: {exc}",
                diagnostics=diag) from exc
    else:
        diag["frame_cap"] = {"applied": False,
                             "reason": "game.cfg not found"}
    encode_args = None
    try:
        from . import media as _media
        nvenc = _media.nvenc_cq_encode_args(
            ffmpeg, CONVERT_NVENC_CQ)
        if nvenc is not None:
            encode_args = nvenc["args"]
            diag["encoder"] = "h264_nvenc"
    except Exception as exc:
        diag["nvenc_unavailable_reason"] = str(exc)
    if encode_args is None:
        diag.setdefault("encoder", "libx264")
    title = (source.get("MONTAGE_CAPTURE_WINDOW_TITLE")
             or DEFAULT_CAPTURE_WINDOW_TITLE)
    diag["window_title"] = title
    audio_dst = str(_Path(dst).with_name(
        _Path(dst).stem + "-game-audio.wav"))
    diag["game_audio"] = {"source": "none",
                          "path": audio_dst,
                          "device": None,
                          "reason": "not started"}
    seek = getattr(api, "seek", None)
    play = getattr(api, "set_playback", None)

    def attempt(use_backend):
        """One capture attempt; returns (proc, started, play_at)."""
        args = external_capture_args(
            ffmpeg, dst, duration + startup_seconds + 1.0,
            window_title=title, encode_args=encode_args,
            backend=use_backend)
        diag["capture_args"] = args
        diag["capture_backend"] = use_backend
        diag["capture_method"] = (
            f"external_ffmpeg_{use_backend}")
        if callable(seek):
            seek(float(start))
        if callable(play):
            play(paused=True, speed=1.0)
        progress(f"外部FFmpegキャプチャ（{use_backend}+NVENC）で"
                 f"撮影します（{duration:.1f}秒、"
                 "カメラはsequence一括）")
        capture_started = clock()
        proc = (popen or _sp.Popen)(
            args, stdin=_sp.PIPE, stdout=_sp.DEVNULL,
            stderr=_sp.PIPE)
        sleep(startup_seconds)
        if proc.poll() is not None:
            err = ""
            try:
                err = proc.stderr.read().decode(
                    "utf-8", "replace")[-300:]
                proc.stderr.close()
            except Exception:
                pass
            raise GameRecordingError(
                f"外部キャプチャ（{use_backend}）を"
                "開始できませんでした: " + err,
                diagnostics=diag)
        return proc, capture_started

    proc = None
    audio_handle = None
    try:
        try:
            proc, capture_started = attempt(backend)
        except GameRecordingError:
            if backend != "ddagrab":
                raise
            # ddagrab unavailable (ffmpeg <6 / DXGI):
            # one gdigrab retry from the same seek point.
            diag["capture_fallback"] = (
                "ddagrab start failed; gdigrab retry")
            progress("ddagrabを開始できなかったため"
                     "gdigrabで撮り直します")
            proc, capture_started = attempt("gdigrab")
        if game_audio:
            starter = audio_starter or start_game_audio_capture
            audio_handle = starter(
                ffmpeg, audio_dst, env=source)
            diag["game_audio"] = {
                k: v for k, v in audio_handle.items()
                if not k.startswith("_")}
            if audio_handle.get("source") == "none":
                progress("ゲーム音は録れませんでした"
                         f"（{audio_handle.get('reason')}）。"
                         "映像のみで続けます")
        play_started = clock()
        if callable(play):
            play(paused=False, speed=1.0)
        diag["play_offset_seconds"] = round(
            play_started - capture_started, 3)
        deadline = play_started + duration
        while clock() < deadline:
            if stop is not None and stop.is_set():
                raise GameRecordingError(
                    "CANCELLED_NO_RETRY", diagnostics=diag)
            if proc.poll() is not None:
                break
            sleep(min(0.1, max(0.0, deadline - clock())))
        if callable(play):
            try:
                play(paused=True, speed=1.0)
            except Exception:
                pass
        try:
            proc.communicate(input=b"q", timeout=30)
        except Exception:
            proc.kill()
            proc.communicate()
        if audio_handle is not None \
                and callable(audio_handle.get("_stop")):
            try:
                diag["game_audio"]["bytes"] = \
                    audio_handle["_stop"]()
            except Exception as exc:
                diag["game_audio"]["stop_error"] = str(exc)
            audio_handle = None
        if not _Path(dst).is_file() \
                or _Path(dst).stat().st_size <= 0:
            raise GameRecordingError(
                "外部キャプチャの出力がありません",
                diagnostics=diag)
        diag["status"] = "finished"
        diag["output_bytes"] = _Path(dst).stat().st_size
        return diag
    except GameRecordingError:
        raise
    except Exception as exc:
        raise GameRecordingError(
            f"外部キャプチャ失敗: {exc}",
            diagnostics=diag) from exc
    finally:
        if audio_handle is not None \
                and callable(audio_handle.get("_stop")):
            try:
                audio_handle["_stop"]()
            except Exception:
                pass
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        if cfg_backup is not None:
            restored = restore_game_cfg(*cfg_backup)
            if isinstance(diag.get("frame_cap"), dict):
                diag["frame_cap"]["restored"] = restored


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
        self._cfg_backup = None  # (path, original bytes)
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
            self.experiment.get("lossless", False))
        kwargs.setdefault("width",
                          self.experiment.get("width"))
        kwargs.setdefault("height",
                          self.experiment.get("height"))
        kwargs.setdefault("codec",
                          self.experiment.get("codec")
                          or "h264")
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
        # fix69 Qwen variant F: FrameCap=60 +
        # WaitForVerticalSync=0 in game.cfg, backed up here
        # and restored in stop() (or on start failure).
        if self.experiment.get("frame_cap"):
            cfg_path = find_game_cfg(self.env)
            if not cfg_path:
                self.diagnostics.update(
                    status="disabled",
                    frame_cap={"applied": False,
                               "reason": "game.cfg not found"},
                    reason="FrameCap用game.cfgが見つかりません")
                return False
            try:
                original = apply_frame_cap_cfg(cfg_path)
            except OSError as exc:
                self.diagnostics.update(
                    status="disabled",
                    frame_cap={"applied": False,
                               "path": cfg_path,
                               "reason": str(exc)},
                    reason=f"game.cfg書き換え失敗: {exc}")
                return False
            self._cfg_backup = (cfg_path, original)
            self.diagnostics["frame_cap"] = {
                "applied": True, "path": cfg_path,
                "frame_cap": 60, "wait_for_vertical_sync": 0,
                "restored": False,
                "note": "client restart may be required "
                        "for cfg to take effect"}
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
                self._restore_cfg()
                self.diagnostics.update(
                    status="disabled",
                    reason=("ゲーム側録画前の再生開始"
                            f"（playback.play）に失敗: {exc}"))
                return False
        codec_used = request.get("codec")
        try:
            self.api.post("/replay/recording", request)
        except Exception as exc:
            # fix69 Gemini h264 priority: official schema is
            # webm/png, so a refused h264 POST retries once
            # as webm instead of losing the variant.
            if request.get("codec") != "h264":
                self._restore_cfg()
                self.diagnostics.update(
                    status="disabled",
                    reason=("ゲーム側録画の開始失敗のため"
                            f"無効化: {exc}"))
                return False
            request = dict(request, codec="webm")
            codec_used = "webm"
            self.diagnostics["codec_fallback"] = (
                f"h264 refused ({exc}); webm")
            try:
                self.api.post("/replay/recording", request)
            except Exception as exc2:
                self._restore_cfg()
                self.diagnostics.update(
                    status="disabled",
                    reason=("ゲーム側録画の開始失敗のため"
                            f"無効化: {exc2}"))
                return False
        self.diagnostics["codec_used"] = codec_used
        self.started = True
        self.diagnostics.update(
            status="recording", reason="",
            request=dict(request),
            recording_method=RECORDING_METHOD,
            recording_experiment=self.experiment,
            recording_variant=(self.variant or {}).get("name"),
            playback_play_before_recording=played)
        return True

    def _restore_cfg(self):
        if self._cfg_backup is None:
            return
        cfg_path, original = self._cfg_backup
        self._cfg_backup = None
        restored = restore_game_cfg(cfg_path, original)
        frame_cap = self.diagnostics.get("frame_cap")
        if isinstance(frame_cap, dict):
            frame_cap["restored"] = restored

    def stop(self) -> bool:
        """Stop recording and restore prior state; never raises."""
        if not self.started:
            self._restore_cfg()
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
            self._restore_cfg()
            return False
        # fix56: do not erase finished/timeout evidence.
        if self.diagnostics.get("status") in (
                "recording", "not_started", None):
            self.diagnostics["status"] = "stopped"
        self._restore_cfg()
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
                         measure_frame_intervals=False,
                         expected_ratio=1.0,
                         trim_accept=False):
    """ffprobe evidence for a game-recorded file, or raise.

    Returns evidence when the file really is a full-size
    video of acceptable length and rate.  fix69 gate:
    effective fps >= 30 AND ``duration_ratio`` in
    [0.70, 1.15]; inside the band but outside 1.0 +/- 2%
    the evidence carries ``retime_required=True`` and
    ``retime_factor=1/ratio`` so convert restores the
    expected duration exactly.  Outside the band (variant C
    1.31, the old 4.0-5.22x takes) this raises
    GameRecordingProbeError and the take is discarded, so
    the caller tries the next variant / conventional
    filming.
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
    expected_ratio = _finite(expected_ratio, "expected_ratio")
    if expected_ratio <= 0:
        raise ValueError("expected_ratio が不正です")
    run = runner or _sp.run
    probe_started = time.monotonic()
    want_frames = expected * fps
    base = {"recording_method": RECORDING_METHOD,
            "recording_experiment": recording_experiment(),
            "expected_seconds": expected,
            "expected_frames": want_frames,
            "expected_fps": fps,
            "expected_width": width, "expected_height": height,
            "expected_ratio": expected_ratio,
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
                "duration_ratio_normalized": (
                    duration / expected / expected_ratio
                    if expected else None),
                "duration_ratio_within_tolerance": bool(
                    expected and duration_ratio_within_tolerance(
                        duration / expected / expected_ratio)),
                "duration_ratio_acceptable": bool(
                    expected and duration_ratio_acceptable(
                        duration / expected / expected_ratio)),
                "duration_ratio_accept_min":
                    DURATION_RATIO_ACCEPT_MIN,
                "duration_ratio_accept_max":
                    DURATION_RATIO_ACCEPT_MAX,
                "retime_factor": retime_factor_for(
                    duration / expected if expected else None,
                    expected_ratio),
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
              f"duration比={evidence['duration_ratio']:.2f}倍"
            f"（正規化{evidence['duration_ratio_normalized']:.2f}"
            "倍））")
    if (w, h) != (width, height):
        raise GameRecordingProbeError(
            f"ゲーム側録画の解像度が違います: {w}x{h}"
            f"（期待 {width}x{height}）。{detail}",
            evidence=evidence)
    # fix70: external capture over-long tail (ratio 1.32
    # measured) is trimmed, not retimed/discarded, when
    # frames suffice.  Game-side takes never trim-accept:
    # their over-long shape is the stretched-take defect.
    evidence["trim_accepted"] = bool(
        trim_accept
        and not evidence["duration_ratio_acceptable"]
        and trim_acceptable(
            evidence["duration_ratio_normalized"],
            frames, expected))
    if evidence["trim_accepted"]:
        evidence["trim_basis"] = (
            "external_capture_tail_excess_trim_"
            "offset_corrected")
        evidence["retime_factor"] = 1.0
    if not evidence["duration_ratio_acceptable"] \
            and not evidence["trim_accepted"]:
        # fix64/fix69 root-cause gate: outside [0.70, 1.15]
        # discard, do not retime.  The caller tries the next
        # variant, then conventional filming.
        evidence["deterministic_failure"] = True
        evidence["retime_factor"] = None
        raise GameRecordingProbeError(
            f"ゲーム側録画の長さが違います"
            f"（duration_ratio異常）: {duration:.2f}秒"
            f"（期待 {expected:.2f}秒、duration比="
            f"{evidence['duration_ratio']:.2f}倍、正規化"
            f"{evidence['duration_ratio_normalized']:.2f}倍、"
            f"許容{DURATION_RATIO_ACCEPT_MIN:.2f}〜"
            f"{DURATION_RATIO_ACCEPT_MAX:.2f}倍）。"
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
    if not evidence.get("trim_accepted") and (
            expected_ratio != 1.0 or not evidence[
                "duration_ratio_within_tolerance"]):
        # fix69: normalized ratio in [0.70, 1.15] but outside
        # +/-2% (or variant E at 0.5x speed) -- accepted;
        # convert retimes by 1/raw_ratio so the take lands on
        # the expected duration exactly (A: 1.95s stretched
        # to 2.52s, E: ~2x duration compressed back to 1x).
        evidence.update(
            retime_required=True,
            retime_basis="duration_ratio_in_accept_band_"
                         "setpts_factor",
            retime_target_seconds=expected,
            original_duration=duration,
            original_fps=rate)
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
                 duplicate_check=False, retime_factor=None,
                 expected_ratio=1.0, trim_start_seconds=0.0,
                 trim_duration_seconds=None,
                 scale_width=None, scale_height=None):
    """FFmpeg argv converting a game-recorded webm to the
    h264 MP4 shape the renderer expects (native rate).

    fix69 retime (probe-gated to duration_ratio in
    [0.70, 1.15] and effective fps >= 30):
    ``setpts=(PTS-STARTPTS)*retime_factor`` with
    retime_factor=1/ratio scales every timestamp so the
    take lands on the expected duration exactly; native
    frame spacing ratios are preserved, no frames are
    dropped or invented, and the first frame stays at t=0
    (sync point preserved).  It must never be used on a
    multi-x stretched take -- probe discards those, and a
    factor outside the accept band is refused here too.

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
    # fix69: only the probe-accepted retime factor scales
    # timestamps, by exactly 1/duration_ratio.
    factor = None
    if retime and retime_factor is not None:
        try:
            factor = float(retime_factor)
        except (TypeError, ValueError):
            factor = None
        if factor is not None and not (
                math.isfinite(factor) and factor > 0
                and duration_ratio_acceptable(
                    (1.0 / factor) / (expected_ratio or 1.0))):
            raise ValueError(
                f"retime倍率が許容範囲外です: {retime_factor!r}"
                "（正規化duration比0.70〜1.15の逆数のみ）")
    if factor is not None and abs(factor - 1.0) > 1e-9:
        filters = [f"setpts=(PTS-STARTPTS)*{factor:.6f}"]
    else:
        filters = ["setpts=PTS-STARTPTS"]
    # fix69 preroll: trim in the retimed timeline, so
    # trim_start is the pre-roll seconds at 1x.
    trim_start = float(trim_start_seconds or 0.0)
    if trim_start > 0 or trim_duration_seconds:
        trim = f"trim=start={trim_start:.6f}"
        if trim_duration_seconds:
            trim += (":end="
                     f"{trim_start + float(trim_duration_seconds):.6f}")
        filters += [trim, "setpts=PTS-STARTPTS"]
    if scale_width and scale_height:
        # Variant D 720p -> renderer 1920x1080 shape.
        filters.append(
            f"scale={int(scale_width)}:{int(scale_height)}"
            ":flags=lanczos")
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
                           duplicate_check=False,
                           retime_factor=None,
                           expected_ratio=1.0,
                           trim_start_seconds=0.0,
                           trim_duration_seconds=None,
                           scale_width=None,
                           scale_height=None):
    """Convert a game-recorded webm to renderer MP4, or raise.

    ``retime=True`` + ``retime_factor=1/ratio`` is the fix69
    timestamp scaling (probe-gated to duration_ratio in
    [0.70, 1.15]; see convert_args).  Callers must not pass
    it for a discarded ratio-abnormal take.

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
              "retime_factor": (float(retime_factor)
                                if retime and retime_factor
                                is not None else None),
              "expected_ratio": expected_ratio,
              "trim_start_seconds": trim_start_seconds,
              "trim_duration_seconds": trim_duration_seconds,
              "scale_width": scale_width,
              "scale_height": scale_height,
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
                       duplicate_check=duplicate_check,
                       retime_factor=retime_factor,
                       expected_ratio=expected_ratio,
                       trim_start_seconds=trim_start_seconds,
                       trim_duration_seconds=
                           trim_duration_seconds,
                       scale_width=scale_width,
                       scale_height=scale_height),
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
def _variant_env_overrides(variant):
    env = {"MONTAGE_RECORDING_ENFORCE_FRAME_RATE":
           "1" if variant.get("enforce_frame_rate") else "0",
           "MONTAGE_RECORDING_LOSSLESS":
           "1" if variant.get("lossless") else "0",
           "MONTAGE_RECORDING_CODEC":
           variant.get("codec") or "h264"}
    if variant.get("fps") is None:
        env["MONTAGE_RECORDING_NO_FPS"] = "1"
    else:
        env["MONTAGE_RECORDING_FPS"] = f"{variant['fps']:g}"
    if variant.get("width"):
        env["MONTAGE_RECORDING_WIDTH"] = str(variant["width"])
    if variant.get("height"):
        env["MONTAGE_RECORDING_HEIGHT"] = str(variant["height"])
    if variant.get("send_replay_speed") is not None:
        env["MONTAGE_RECORDING_SEND_REPLAY_SPEED"] = (
            f"{variant['send_replay_speed']:g}")
    if variant.get("frame_cap"):
        env["MONTAGE_RECORDING_FRAME_CAP"] = "1"
    if variant.get("external_capture"):
        env["MONTAGE_RECORDING_EXTERNAL_CAPTURE"] = "1"
    return env


#: Diagnostic conditions mirror production variants A-F.
RECORDING_DIAGNOSTIC_CONDITIONS = tuple(
    (v["name"], _variant_env_overrides(v))
    for v in RECORDING_VARIANTS)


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
    in RECORDING_DIAGNOSTIC_CONDITIONS -- production
    variants (external-capture main, A-D, FrameCap F) -- with
    0.75s pre/post-roll (trimmed in production),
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
                "MONTAGE_RECORDING_LOSSLESS",
                "MONTAGE_RECORDING_WIDTH",
                "MONTAGE_RECORDING_HEIGHT",
                "MONTAGE_RECORDING_CODEC",
                "MONTAGE_RECORDING_FRAME_CAP",
                "MONTAGE_RECORDING_EXTERNAL_CAPTURE"):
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
                 "effective_fps": None, "probe_passed": False,
                 "preferred": False, "retime_factor": None,
                 "retime_required": False,
                 "duplicate_qa": None, "duplicate_ratio": None}
        record_start, record_end, pre, post = preroll_window(
            start, end)
        entry["preroll_seconds"] = pre
        entry["postroll_seconds"] = post
        entry["record_window"] = {
            "start": record_start, "end": record_end}
        progress(f"自動診断：{name}（{experiment['label']}）"
                 "を撮影します")
        try:
            if sequence:
                from .sequence_capture import post_sequence
                post_sequence(api, sequence)
            seek = getattr(api, "seek", None)
            if callable(seek):
                seek(record_start)
            if experiment.get("external_capture"):
                clip = clip.with_suffix(".mp4")
                entry["output"] = str(clip)
                diag = record_external_capture(
                    api, ffmpeg, str(clip),
                    record_start, record_end,
                    stop=stop, progress=progress, env=cond_env)
            else:
                diag = record_game_take(
                    api, str(clip), record_start, record_end,
                    stop=stop, progress=progress,
                    timeout=timeout, env=cond_env)
            entry["playback_slope"] = diag.get("playback_slope")
            entry["request"] = diag.get("request")
            entry["codec_used"] = diag.get("codec_used")
            entry["codec_fallback"] = diag.get("codec_fallback")
            entry["frame_cap"] = diag.get("frame_cap")
            entry["capture_method"] = diag.get("capture_method")
            entry["capture_backend"] = diag.get(
                "capture_backend")
            entry["game_audio"] = diag.get("game_audio")
            entry["play_offset_seconds"] = diag.get(
                "play_offset_seconds")
            entry["status"] = "recorded"
        except Exception as exc:
            entry["error"] = str(exc)
            diag = getattr(exc, "diagnostics", None) or {}
            entry["playback_slope"] = diag.get("playback_slope")
            entry["request"] = diag.get("request")
            entry["codec_used"] = diag.get("codec_used")
            entry["codec_fallback"] = diag.get("codec_fallback")
            entry["frame_cap"] = diag.get("frame_cap")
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
                    expected_seconds=record_end - record_start,
                    fps=experiment["fps"] or 60,
                    width=experiment.get("width") or 1920,
                    height=experiment.get("height") or 1080,
                    expected_ratio=experiment.get(
                        "expected_ratio") or 1.0,
                    measure_frame_intervals=True,
                    trim_accept=bool(
                        experiment.get("external_capture")))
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
            entry["duration_ratio_normalized"] = probe.get(
                "duration_ratio_normalized")
            entry["expected_ratio"] = probe.get("expected_ratio")
            entry["diagnosis"] = probe.get(
                "duration_ratio_diagnosis")
            entry["frame_intervals"] = probe.get(
                "frame_intervals")
            verdict = probe_verdict(probe)
            entry["effective_fps"] = verdict["effective_fps"]
            entry["probe_passed"] = verdict["passed"]
            entry["preferred"] = verdict["preferred"]
            entry["retime_factor"] = verdict["retime_factor"]
            entry["retime_required"] = \
                verdict["retime_required"]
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
        "duration_ratio_accept_min":
            DURATION_RATIO_ACCEPT_MIN,
        "duration_ratio_accept_max":
            DURATION_RATIO_ACCEPT_MAX,
        "min_effective_fps": MIN_EFFECTIVE_FPS,
        "preroll_seconds": PREROLL_SECONDS,
        "postroll_seconds": POSTROLL_SECONDS,
        "summary_ja": (
            "撮影バリアント（本命外部キャプチャ+A〜D+F）の"
            "比較です。合格は正規化長さ比"
            "0.70〜1.15（外部キャプチャの長尺は余分トリムで採用可）"
            "かつ実効30fps以上（50fps以上が望ましい、"
            "長さ比が1.00±0.02の外はretimeで期待尺に合わせます）。"
            f"probe合格：{passed or 'なし'}。"
            + (f"最良：{best['name']}"
               f"（実効{best.get('effective_fps')}fps、"
               f"長さ比{best.get('duration_ratio')}倍、"
               f"retime倍率{best.get('retime_factor')}）。"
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
