"""Optional editing tools: Beat This!, PySceneDetect and Ollama.

Every integration here is deliberately optional.  Importing this
module never imports a heavy third-party package, and every public
entry point returns ``(None, report)`` instead of raising when the
package, model, local service or its output is unavailable/invalid.
The caller therefore always has the existing rule/heuristic path as
its fallback and production is never stopped by an optional tool.

Configuration (project ``optional_tools`` dict, environment wins):

* ``beat_this`` / ``MONTAGE_BEAT_THIS``: default on when installed.
* ``pyscenedetect`` / ``MONTAGE_PYSCENEDETECT``: default on when
  installed.
* ``ollama_presentation`` / ``MONTAGE_OLLAMA_PRESENTATION``:
  default off; ``ollama_model`` / ``MONTAGE_OLLAMA_MODEL`` selects
  the already-installed local model (default
  ``qwen3-janetto-text-v2:latest``).

This module never downloads anything.  Since fix47 the normal
Beat This! path is the isolated venv installed by
``beat_this_env`` (one-click setup at launch / from the GUI,
approved free download): inference runs in that venv as a separate
process, so the app never imports torch.  A manually installed
in-process ``beat_this`` package remains supported as a fallback
through its documented ``File2Beats`` Python API.  Any failure
falls back to heuristic estimation.  Demucs is intentionally not
integrated in this batch:
it adds a second heavy PyTorch dependency and its pretrained-weight
licence is unclear, while Beat This! already covers beat/downbeat
detection for this app.
"""
from __future__ import annotations

import importlib
import json
import math
import os
import re
import tempfile
from pathlib import Path

from .planner import FPS, PlanError

SCHEMA = "AC_MONTAGE_OPTIONAL_TOOLS_V1"
TRANSITIONS = ("dissolve",)  # fix61: xfade fade = through black
GRADE_NAMES = ("unified",)
# fix79 (DeepSeek): local AI decides tier / LUT / punch /
# transition / slow depth.  fix81 adds camera_preset: the AI
# picks one of eight preset names, rules convert it to filming
# params under janetto-measured caps (camera_presets.py).
# No kill text (abolished fix59), no beat/audio decisions,
# and the AI never emits raw angles or distances.
LUT_NAMES = ("warm", "greencut", "sun")
TIERS = ("quiet", "medium", "hot")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,80}$")


def _env_bool(name):
    value = os.environ.get(name)
    if value is None:
        return None
    value = value.strip().casefold()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off", ""):
        return False
    return None


def optional_config(project=None):
    """Validated optional-tool configuration with safe defaults."""
    raw = {}
    if isinstance(project, dict) and isinstance(
            project.get("optional_tools"), dict):
        raw = project["optional_tools"]
    config = {
        "beat_this": True,
        "pyscenedetect": True,
        "ollama_presentation": False,
        "ollama_model": "qwen3-janetto-text-v2:latest",
        "beat_this_checkpoint": "final0",
        "beat_this_device": "cpu",
    }
    for key in ("beat_this", "pyscenedetect", "ollama_presentation"):
        if isinstance(raw.get(key), bool):
            config[key] = raw[key]
    for key in ("ollama_model", "beat_this_checkpoint",
                "beat_this_device"):
        if isinstance(raw.get(key), str) and raw[key].strip():
            config[key] = raw[key].strip()
    for key, env in (
            ("beat_this", "MONTAGE_BEAT_THIS"),
            ("pyscenedetect", "MONTAGE_PYSCENEDETECT"),
            ("ollama_presentation", "MONTAGE_OLLAMA_PRESENTATION")):
        value = _env_bool(env)
        if value is not None:
            config[key] = value
    for key, env in (
            ("ollama_model", "MONTAGE_OLLAMA_MODEL"),
            ("beat_this_checkpoint", "MONTAGE_BEAT_THIS_CHECKPOINT"),
            ("beat_this_device", "MONTAGE_BEAT_THIS_DEVICE")):
        value = os.environ.get(env, "").strip()
        if value:
            config[key] = value
    if not _MODEL_RE.fullmatch(config["ollama_model"]):
        config["ollama_presentation"] = False
        config["ollama_model"] = "qwen3-janetto-text-v2:latest"
    if config["beat_this_device"] not in ("cpu", "cuda", "auto"):
        config["beat_this_device"] = "cpu"
    # A checkpoint is either a Beat This! named checkpoint or a local
    # path the user installed themselves.  Never accept a URL here:
    # this module must not turn production into a download step.
    checkpoint = config["beat_this_checkpoint"]
    if "://" in checkpoint or len(checkpoint) > 512:
        config["beat_this"] = False
        config["beat_this_checkpoint"] = "final0"
    return config


def _report(tool, status, reason=""):
    return {"tool": tool, "status": status, "reason": str(reason)[:240]}


def _finite_times(values, duration, *, minimum=0):
    try:
        times = [float(v) for v in values]
    except (TypeError, ValueError):
        return None
    if len(times) < minimum or len(times) > 20000:
        return None
    if any(not math.isfinite(t) or t < -0.05 or t > duration + 0.05
           for t in times):
        return None
    times = sorted(max(0.0, min(duration, t)) for t in times)
    deduped = []
    for t in times:
        if deduped and t - deduped[-1] < 0.05:
            continue
        deduped.append(round(t, 6))
    return deduped if len(deduped) >= minimum else None


def validate_beat_result(beats, downbeats, duration):
    """Validate Beat This! output; return a plain dict or None."""
    if not isinstance(duration, (int, float)) \
            or not math.isfinite(float(duration)) or duration < 4:
        return None
    duration = float(duration)
    beats = _finite_times(beats, duration, minimum=4)
    downbeats = _finite_times(downbeats, duration, minimum=1)
    if beats is None or downbeats is None:
        return None
    # Downbeats are a subset of beats musically.  Snap each one to a
    # nearby beat (within 90ms); unsnappable downbeats are dropped,
    # and a result with none left is not trusted.
    snapped = []
    for down in downbeats:
        nearest = min(beats, key=lambda b: abs(b - down))
        if abs(nearest - down) <= 0.09 and nearest not in snapped:
            snapped.append(nearest)
    if not snapped:
        return None
    gaps = [b - a for a, b in zip(beats, beats[1:]) if 0.2 <= b - a <= 2.0]
    if len(gaps) < 3:
        return None
    gaps.sort()
    median_gap = gaps[len(gaps) // 2]
    return {
        "beats": beats,
        "downbeats": snapped,
        "bpm": round(60.0 / median_gap, 3),
        "confidence": 0.95,
    }


def analyze_beat_this(music, ffmpeg, seconds, start, config=None, *,
                      importer=None, runner=None):
    """Beat/downbeat detection via optional Beat This!.

    Returns ``(result_or_None, report)`` and never raises for a
    missing package/model or invalid output.  ``runner`` is a test
    seam receiving ``(audio_path, config)`` and returning
    ``(beats, downbeats)``; production uses ``File2Beats`` on a
    temporary WAV containing only the selected music section, so all
    returned times are section-relative like the heuristic analysis.
    """
    config = config or optional_config()
    if not config.get("beat_this", True):
        return None, _report("beat_this", "DISABLED")
    # fix47: prefer the isolated venv worker.  An explicitly
    # injected importer/runner (tests, manual installs) skips it so
    # the seam keeps its exact previous meaning.
    use_worker = False
    if runner is None and importer is None:
        from . import beat_this_env
        env_status = beat_this_env.status()
        use_worker = env_status["state"] == "ready"
    importer = importer or importlib.import_module
    file2beats = None
    audio2beats = None
    if runner is None and not use_worker:
        try:
            module = importer("beat_this.inference")
            file2beats = getattr(module, "File2Beats")
            # fix52: prefer the tensor entry point; File2Beats
            # loads via torchaudio, which needs TorchCodec since
            # 2.9 and fails on the PC (see beat_this_worker).
            audio2beats = getattr(module, "Audio2Beats", None)
        except Exception as exc:  # ImportError and broken installs
            return None, _report(
                "beat_this", "NOT_INSTALLED",
                f"{type(exc).__name__}: {exc}"[:300])  # fix50 reason recorded
    temp_path = None
    try:
        if runner is None:
            from . import media
            fd, temp_name = tempfile.mkstemp(
                prefix="montage-beat-this-", suffix=".wav")
            os.close(fd)
            temp_path = Path(temp_name)
            # prepare_candidate removes the empty mkstemp file so the
            # -n FFmpeg call cannot adopt a stale/empty candidate.
            media.prepare_candidate(temp_path)
            media.call([
                ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-n",
                "-ss", f"{float(start):.9f}",
                "-protocol_whitelist", "file,pipe", "-i", str(music),
                "-t", f"{float(seconds):.9f}", "-map", "0:a:0", "-vn",
                "-ac", "1", "-ar", "22050", "-c:a", "pcm_s16le",
                str(temp_path)], timeout=180)
            media.verify_candidate(
                temp_path, expected_seconds=float(seconds), tolerance=0.25)
            audio_path = str(temp_path)
        else:
            audio_path = str(music)
        if runner is not None:
            beats, downbeats = runner(audio_path, config)
        elif use_worker:
            from . import beat_this_env
            timeout = int(max(300, min(1800, float(seconds) * 2)))
            beats, downbeats, _payload = \
                beat_this_env.analyze_via_worker(
                    audio_path, config, timeout=timeout)
        else:
            device = config.get("beat_this_device", "cpu")
            if device == "auto":
                device = "cuda"
            # fix52: decode our mono 22050 Hz PCM WAV ourselves
            # and use Audio2Beats when available; File2Beats is
            # only the fallback for older installs / non-PCM.
            signal = rate = None
            if audio2beats is not None:
                try:
                    from .beat_this_worker import load_wav_signal
                    signal, rate = load_wav_signal(audio_path)
                except Exception:
                    signal = rate = None
            cls = audio2beats if signal is not None else file2beats
            try:
                tracker = cls(
                    checkpoint_path=config.get(
                        "beat_this_checkpoint", "final0"),
                    device=device, dbn=False)
            except TypeError:
                # Older/newer API without one of the keyword names:
                # retry with the documented minimal construction.
                tracker = cls(
                    checkpoint_path=config.get(
                        "beat_this_checkpoint", "final0"))
            if signal is not None:
                beats, downbeats = tracker(signal, rate)
            else:
                beats, downbeats = tracker(audio_path)
        result = validate_beat_result(beats, downbeats, seconds)
        if result is None:
            return None, _report("beat_this", "INVALID_OUTPUT")
        result["method"] = "BEAT_THIS"
        return result, _report(
            "beat_this", "USED",
            "isolated venv worker" if use_worker else "in-process")
    except Exception as exc:
        return None, _report(
            "beat_this", "FAILED",
            f"{type(exc).__name__}: {exc}"[:300])  # fix50
    finally:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _scene_seconds(value):
    """Seconds from a PySceneDetect timecode-like object, or None."""
    for attr in ("get_seconds", "seconds"):
        candidate = getattr(value, attr, None)
        try:
            seconds = candidate() if callable(candidate) else candidate
            if isinstance(seconds, (int, float)) \
                    and math.isfinite(float(seconds)):
                return float(seconds)
        except Exception:
            pass
    frame = getattr(value, "frame_num", None)
    fps = getattr(value, "framerate", None) or getattr(value, "fps", None)
    try:
        if frame is not None and fps:
            return float(frame) / float(fps)
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    if isinstance(value, (int, float)) and math.isfinite(float(value)):
        return float(value)
    return None


def _sample_motion(cv2, path, start_frame, end_frame):
    """Mean sampled frame difference (0..1), bounded work.

    PySceneDetect brings OpenCV with it.  Scene cuts alone say little
    about gameplay motion, so the optional measurement combines the
    detector's cut list with sampled frame differences from the same
    optional install.  At most 13 frames per shot are decoded.
    """
    capture = cv2.VideoCapture(str(path))
    try:
        if not capture.isOpened():
            return None
        span = max(1, int(end_frame) - int(start_frame))
        count = min(13, max(2, span // 15 + 1))
        positions = [int(start_frame + span * i / (count - 1))
                     for i in range(count)]
        previous = None
        diffs = []
        for position in positions:
            capture.set(getattr(cv2, "CAP_PROP_POS_FRAMES", 1), position)
            ok, frame = capture.read()
            if not ok or frame is None:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            gray = cv2.resize(gray, (160, 90))
            if previous is not None:
                diff = cv2.absdiff(gray, previous)
                diffs.append(float(diff.mean()) / 255.0)
            previous = gray
        if not diffs:
            return None
        # Typical gameplay mean-abs-diff at this size is a few
        # percent; 0.12 saturates the normalized score.
        return max(0.0, min(1.0, (sum(diffs) / len(diffs)) / 0.12))
    finally:
        capture.release()


def measure_scene_motion(plan, default_source, config=None, *,
                         importer=None, detector=None, sampler=None):
    """Per-shot motion/activity via optional PySceneDetect.

    Returns ``(motion_by_shot_id_or_None, report)``.  Missing package
    or any measurement failure returns None; judgment then keeps the
    exact rule-only behaviour.  Work is bounded by shot count and by
    sampled frames; whole recordings are never decoded frame by
    frame by this adapter.
    """
    config = config or optional_config()
    if not config.get("pyscenedetect", True):
        return None, _report("pyscenedetect", "DISABLED")
    shots = plan.get("shots") if isinstance(plan, dict) else None
    if not isinstance(shots, list) or not shots or len(shots) > 200:
        return None, _report("pyscenedetect", "INVALID_PLAN")
    importer = importer or importlib.import_module
    detect = detector
    content_detector = None
    cv2 = None
    if detector is None or sampler is None:
        try:
            scenedetect = importer("scenedetect")
            cv2 = importer("cv2")
            detect = detector or getattr(scenedetect, "detect")
            content_detector = getattr(scenedetect, "ContentDetector")
        except Exception as exc:
            return None, _report(
                "pyscenedetect", "NOT_INSTALLED", type(exc).__name__)
    sampler = sampler or _sample_motion
    try:
        # Group ranges by source file.  Dor-clip shots carry their
        # own source_file; ordinary shots use the recording.  A shot
        # with neither (replay-only) simply gets no measurement.
        by_source = {}
        for shot in shots:
            source = shot.get("source_file") or default_source
            if source:
                by_source.setdefault(str(source), []).append(shot)
        if not by_source:
            return None, _report("pyscenedetect", "NO_SOURCE")
        motion = {}
        for source, source_shots in by_source.items():
            cuts = []
            try:
                scenes = detect(source, content_detector())
                for scene in scenes or []:
                    if isinstance(scene, (list, tuple)) and scene:
                        seconds = _scene_seconds(scene[0])
                        if seconds is not None and seconds > 0:
                            cuts.append(seconds)
            except Exception:
                # Cut detection is advisory; sampled motion below can
                # still provide the judgment input on its own.
                cuts = []
            for shot in source_shots:
                start = int(shot.get("source_start", 0))
                end = int(shot.get("source_end", start))
                sampled = sampler(cv2, source, start, end)
                if sampled is None:
                    continue
                duration = max(0.1, (end - start) / FPS)
                inside = sum(1 for cut in cuts
                             if start / FPS <= cut < end / FPS)
                cut_score = min(1.0, inside / max(1.0, duration))
                motion[shot["shot_id"]] = round(
                    max(0.0, min(1.0, 0.8 * float(sampled)
                                 + 0.2 * cut_score)), 4)
        if not motion:
            return None, _report("pyscenedetect", "NO_MEASUREMENT")
        return motion, _report("pyscenedetect", "USED")
    except Exception as exc:
        return None, _report("pyscenedetect", "FAILED", type(exc).__name__)


# fix86: the local model does not know "janetto" -- embed the
# measured definition (janetto study v3.1, 830 clips) in every
# prompt instead of assuming the name means anything.  NOT
# DeepSeek's guess (1-3s cuts / film grain): grain was abolished
# as block noise and one fight is one cut.
JANETTO_STYLE = (
    "Reference style (janetto, measured from 830 clips): "
    "open wide so positioning reads, push in and shift colour "
    "only at the peak; one fight is one cut, no rapid cutting; "
    "camera moves slowly (orbit about 2 deg/s, push-in "
    "occupancy +20-35%/s for 1-2.5s at the kill); pitch falls "
    "from about 56deg wide toward 20deg on the push; subject "
    "depth-of-field and fog, warm fog colour; skill and skin "
    "effects are the colour peak -- emphasise them with sun "
    "LUT, stronger punch and deeper slow on skill moments, "
    "while quiet build-up stays restrained greencut. ")

# fix88 janetto few-shot: concrete in-cap examples teach the
# numeric model what the measured style means per situation,
# including beat alignment (音ハメ): accents land ON the
# beat/downbeat, never between beats.
JANETTO_FEWSHOT = (
    "Examples (follow this pattern):\n"
    "- quiet build-up, energy 0.3, kill off-beat: tier quiet, "
    "greencut, punch 0.03, slow 0.75, bloom 0.10, shake 0.5, "
    "flash 0.35, beat_accent 0.2, camera wide_establish.\n"
    "- skill kill on the downbeat, energy 0.8: tier hot, sun, "
    "punch 0.10, slow 0.45, bloom 0.28, shake 1.3, flash "
    "0.60, beat_accent 1.0, camera push_in.\n"
    "- multi-kill, energy 0.7, kill on a beat: tier hot, "
    "warm, punch 0.08, slow 0.50, bloom 0.22, shake 1.2, "
    "flash 0.55, beat_accent 0.8, camera wide_establish "
    "(stay wide so every kill reads).\n"
    "- finale on the downbeat: tier hot, warm, punch 0.11, "
    "slow 0.40, bloom 0.30, shake 1.5, flash 0.65, "
    "beat_accent 1.0, camera low_hero.\n"
    "Weak pattern to avoid: every shot hot/sun with max "
    "punch regardless of energy or beat position -- no "
    "contrast, accents between beats.\n")

def presentation_schema(shot_ids):
    """JSON schema for the bounded Ollama presentation choice.

    fix79: tier, LUT, zoom punch, transition length and slow
    depth.  Bounds mirror the renderer caps (punch zoom
    <=0.11, xfade <=0.15s mosaic cap, slow 0.40-0.80) so a
    valid AI answer can never exceed what rules may emit.
    fix81: camera_preset is one of the eight preset names.
    """
    from .camera_presets import PRESET_NAMES
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "shots": {
                "type": "array",
                "minItems": len(shot_ids),
                "maxItems": len(shot_ids),
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "shot_id": {"type": "string",
                                    "enum": list(shot_ids)},
                        "tier": {"type": "string", "enum": list(TIERS)},
                        "lut": {"type": "string",
                                "enum": list(LUT_NAMES)},
                        "transition": {"type": "string",
                                       "enum": list(TRANSITIONS)},
                        "transition_seconds": {
                            "type": "number",
                            "minimum": 0.08, "maximum": 0.15},
                        "punch": {"type": "number",
                                  "minimum": 0.0, "maximum": 0.11},
                        "slow_min_speed": {
                            "type": "number",
                            "minimum": 0.40, "maximum": 0.80},
                        "camera_preset": {
                            "type": "string",
                            "enum": list(PRESET_NAMES)},
                        # fix87 effect strength (bounded)
                        "bloom_opacity": {
                            "type": "number",
                            "minimum": 0.05, "maximum": 0.30},
                        "shake": {"type": "number",
                                  "minimum": 0.0, "maximum": 1.5},
                        "flash_brightness": {
                            "type": "number",
                            "minimum": 0.30, "maximum": 0.65},
                        # fix88 beat accent strength (音ハメ)
                        "beat_accent": {
                            "type": "number",
                            "minimum": 0.0, "maximum": 1.0},
                    },
                    "required": ["shot_id", "tier", "lut",
                                 "transition",
                                 "transition_seconds", "punch",
                                 "slow_min_speed", "camera_preset",
                                 "bloom_opacity", "shake",
                                 "flash_brightness"],
                },
            },
        },
        "required": ["shots"],
    }


def _bounded_number(value, lo, hi):
    if isinstance(value, bool) \
            or not isinstance(value, (int, float)) \
            or not math.isfinite(float(value)) \
            or not lo <= float(value) <= hi:
        return None
    return round(float(value), 4)


def validate_presentation_choice(value, shot_ids):
    """Validate an Ollama choice exactly; return rows or None.

    fix81 rows add camera_preset (eight names); fix79 rows
    (without it) and the pre-fix79 shape (grade +
    callout_scale) is still accepted and normalised with
    rule defaults (None = keep rule value), so old plans /
    recorded choices stay readable; kill text itself is
    never re-enabled by either shape.
    """
    if not isinstance(value, dict) or set(value) != {"shots"}:
        return None
    rows = value.get("shots")
    if not isinstance(rows, list) or len(rows) != len(shot_ids):
        return None
    seen = set()
    out = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        keys = set(row)
        if keys in ({"shot_id", "tier", "lut", "transition",
                     "transition_seconds", "punch",
                     "slow_min_speed"},
                    {"shot_id", "tier", "lut", "transition",
                     "transition_seconds", "punch",
                     "slow_min_speed", "camera_preset"},
                    {"shot_id", "tier", "lut", "transition",
                     "transition_seconds", "punch",
                     "slow_min_speed", "camera_preset",
                     "bloom_opacity", "shake",
                     "flash_brightness"},
                    {"shot_id", "tier", "lut", "transition",
                     "transition_seconds", "punch",
                     "slow_min_speed", "camera_preset",
                     "bloom_opacity", "shake",
                     "flash_brightness", "beat_accent"}):
            if row["lut"] not in LUT_NAMES:
                return None
            transition_seconds = _bounded_number(
                row["transition_seconds"], 0.08, 0.15)
            punch = _bounded_number(row["punch"], 0.0, 0.11)
            slow = _bounded_number(
                row["slow_min_speed"], 0.40, 0.80)
            if transition_seconds is None or punch is None \
                    or slow is None:
                return None
            from .camera_presets import PRESET_NAMES
            preset = row.get("camera_preset")
            if preset is not None and preset not in PRESET_NAMES:
                return None
            bloom = _bounded_number(
                row.get("bloom_opacity"), 0.05, 0.30) \
                if "bloom_opacity" in row else None
            shake = _bounded_number(row.get("shake"), 0.0, 1.5) \
                if "shake" in row else None
            flash = _bounded_number(
                row.get("flash_brightness"), 0.30, 0.65) \
                if "flash_brightness" in row else None
            if "bloom_opacity" in row and (
                    bloom is None or shake is None
                    or flash is None):
                return None
            beat_accent = _bounded_number(
                row.get("beat_accent"), 0.0, 1.0) \
                if "beat_accent" in row else None
            if "beat_accent" in row and beat_accent is None:
                return None
            picked = {"lut": row["lut"],
                      "transition_seconds": transition_seconds,
                      "punch": punch, "slow_min_speed": slow,
                      "camera_preset": preset,
                      "bloom_opacity": bloom, "shake": shake,
                      "flash_brightness": flash,
                      "beat_accent": beat_accent}
        elif keys == {"shot_id", "tier", "grade", "transition",
                      "callout_scale"}:
            if row["grade"] not in GRADE_NAMES \
                    or _bounded_number(
                        row["callout_scale"], 0.7, 1.4) is None:
                return None
            picked = {"lut": None, "transition_seconds": None,
                      "punch": None, "slow_min_speed": None,
                      "camera_preset": None,
                      "bloom_opacity": None, "shake": None,
                      "flash_brightness": None,
                      "beat_accent": None}
        else:
            return None
        if row["shot_id"] not in shot_ids or row["shot_id"] in seen:
            return None
        if row["tier"] not in TIERS \
                or row["transition"] not in TRANSITIONS:
            return None
        seen.add(row["shot_id"])
        out.append({"shot_id": row["shot_id"],
                    "tier": row["tier"],
                    "transition": row["transition"], **picked})
    return out if seen == set(shot_ids) else None


def choose_presentation_ollama(plan, judgment, config=None, *,
                               request=None):
    """Ask local Ollama to choose presentation vocabulary per shot.

    Numeric features only: no paths, player names, frames or free
    text from the project reach the prompt.  Any connection, model,
    schema or validation failure returns ``(None, report)`` so the
    caller keeps the rule judgment unchanged.
    """
    config = config or optional_config()
    if not config.get("ollama_presentation"):
        return None, _report("ollama_presentation", "DISABLED")
    model = config.get("ollama_model", "qwen3-janetto-text-v2:latest")
    if not _MODEL_RE.fullmatch(str(model)):
        return None, _report("ollama_presentation", "INVALID_MODEL")
    rows = (judgment or {}).get("shots") or []
    shot_ids = [row.get("shot_id") for row in rows]
    if not rows or len(rows) > 64 or any(
            not isinstance(s, str) for s in shot_ids) \
            or len(set(shot_ids)) != len(shot_ids):
        return None, _report("ollama_presentation", "INVALID_PLAN")
    if request is None:
        from .direction import _request
        request = _request
    from .camera_presets import preset_menu_text, rule_suggested_preset
    # fix88 音ハメ features: where the kill anchor sits against
    # the measured beat/downbeat grid (seconds, signed).
    from .planner import FPS as _FPS
    _anchors = {s.get("shot_id"): s.get("anchor_output")
                for s in (plan or {}).get("shots") or []}
    def _beat_offset(frames, anchor):
        if not frames or not isinstance(anchor, int):
            return None
        nearest = min(frames, key=lambda f: abs(f - anchor))
        return round((anchor - nearest) / _FPS, 3)
    features = [{
        "shot_id": row["shot_id"],
        "camera_preset_rule": rule_suggested_preset(row),
        "position": row.get("position"),
        "tier_rule": row.get("tier"),
        "energy": row.get("energy"),
        "bpm": row.get("bpm"),
        "kill_count": row.get("kill_count"),
        "assist_count": row.get("assist_count"),
        "multi_kill": bool(row.get("multi_kill")),
        "climax_aligned": bool(row.get("climax_aligned")),
        "is_final": bool(row.get("is_final")),
        "motion": row.get("motion"),
        "beat_offset_seconds": _beat_offset(
            (plan or {}).get("beat_frames") or [],
            _anchors.get(row["shot_id"])),
        "downbeat_offset_seconds": _beat_offset(
            (plan or {}).get("downbeat_frames") or [],
            _anchors.get(row["shot_id"])),
    } for row in rows]
    schema = presentation_schema(shot_ids)
    prompt = (
        JANETTO_STYLE + JANETTO_FEWSHOT
        + "Choose montage presentation and camera for each shot: "
        "tier, LUT (warm/greencut/sun), zoom punch (0-0.11), "
        "transition length (0.08-0.15s), slow depth "
        "(slow_min_speed 0.40 deep to 0.80 shallow), "
        "camera_preset, bloom_opacity (0.05-0.30; glowing "
        "skin/skill effects 0.25+, dark scenes 0.15), shake "
        "(0-1.5; multi-kill/finale 1.3+, quiet 0.5) and "
        "flash_brightness (0.30-0.65 kill flash) and "
        "beat_accent (0-1: how hard the accent lands on the "
        "beat -- kill on a downbeat "
        "(downbeat_offset_seconds near 0) gets 0.9-1.0, on a "
        "beat 0.6-0.8, between beats 0.1-0.3 so nothing "
        "accents off-beat; scale punch/flash/shake with it). "
        "Finale "
        "must be hot with the deepest "
        "slow; climax/multi-kill shots hot/sun; quiet shots "
        "restrained with greencut and small punch. Camera: "
        "wide shots read positioning, push in only at the peak, "
        "multi-kill/teamfight stays wide, low_hero only for "
        "the finale, orbit direction never reverses between "
        "shots; camera_preset_rule is the rule suggestion. "
        "Use only the schema values. Return JSON only.\n"
        "Camera presets:\n" + preset_menu_text() + "\n"
        "Features: " + json.dumps(features, ensure_ascii=False,
                                  allow_nan=False)
        + "\nSchema: " + json.dumps(schema))
    try:
        entries = request("GET", "/api/tags", timeout=5).get("models")
        if not isinstance(entries, list) or not any(
                isinstance(x, dict) and x.get("name") == model
                for x in entries):
            return None, _report(
                "ollama_presentation", "MODEL_NOT_INSTALLED")
        response = request("POST", "/api/generate", {
            "model": model, "prompt": prompt, "stream": False,
            "format": schema, "keep_alive": 0, "think": False,
            "options": {"temperature": 0.1,
                        "num_predict": 256 + 128 * len(rows),
                        "num_ctx": 4096},
        }, timeout=120)
        if response.get("done") is not True \
                or response.get("model") != model:
            return None, _report("ollama_presentation", "INVALID_OUTPUT")
        try:
            value = json.loads(response["response"])
        except Exception:
            return None, _report(
                "ollama_presentation", "INVALID_OUTPUT")
    except Exception as exc:
        return None, _report(
            "ollama_presentation", "UNAVAILABLE", type(exc).__name__)
    choice = validate_presentation_choice(value, shot_ids)
    if choice is None:
        return None, _report("ollama_presentation", "INVALID_OUTPUT")
    return choice, _report("ollama_presentation", "USED")


def optional_report(config, reports):
    """Plan/manifest record of what was used or fell back."""
    return {
        "schema": SCHEMA,
        "config": {
            key: config.get(key) for key in (
                "beat_this", "pyscenedetect", "ollama_presentation",
                "ollama_model")
        },
        "tools": list(reports),
        "demucs": {
            "tool": "demucs", "status": "NOT_INTEGRATED",
            "reason": "heavy PyTorch dependency and unclear "
                      "pretrained-weight licence; Beat This! covers "
                      "beat/downbeat detection for this app",
        },
    }
