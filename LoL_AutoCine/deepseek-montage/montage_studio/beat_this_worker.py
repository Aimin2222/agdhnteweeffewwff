"""Beat This! worker: runs inside the isolated venv process.

Protocol: one JSON request on stdin
``{"audio_path": ..., "checkpoint": "final0", "device": "cpu"}``
and exactly one JSON line on stdout:
``{"ok": true, "beats": [...], "downbeats": [...],
  "versions": {...}}`` or ``{"ok": false, "error": "..."}``.

Everything else (torch warnings, checkpoint download progress) is
redirected to stderr so stdout stays machine-readable.  This
module is only ever imported by the venv Python created by
``beat_this_env`` (plus its WAV loader, which ``optional_tools``
reuses for a manual in-process install); the app process never
imports torch.

fix52: do NOT use ``File2Beats`` for our own WAV files.  It loads
audio through ``torchaudio.load``, and since torchaudio 2.9 that
routes through TorchCodec, which is not installed by the setup
and needs FFmpeg *shared* libraries that the usual static Windows
FFmpeg build does not provide.  beat_this then falls back to
soundfile/madmom (also absent) and raises the opaque
``RuntimeError: Could not load audio from "...click.wav"`` even
though the WAV is a canonical mono 22050 Hz 16-bit PCM file.
Both callers (setup self-test and production) always hand us
exactly that format, so we decode PCM WAV ourselves with the
standard library and pass the signal to ``Audio2Beats`` -- the
documented tensor entry point -- bypassing torchaudio loading
entirely.  ``File2Beats`` remains only as a fallback for files
our loader rejects (e.g. float WAV), where the soundfile package
installed by the setup can read them.
"""
from __future__ import annotations

import io
import json
import sys
import wave


def load_wav_signal(path):
    """Decode a PCM WAV file to ``(mono float64 signal, rate)``.

    Supports 8/16/24/32-bit PCM, any channel count (mixed down to
    mono, matching beat_this's own ``signal.mean(1)``) and any
    sample rate (``Audio2Beats`` resamples to 22050 Hz via soxr).
    Raises ``ValueError``/``wave.Error``/``OSError`` with a
    specific reason instead of beat_this's opaque message.
    """
    import numpy as np

    with wave.open(str(path), "rb") as wav:
        channels = wav.getnchannels()
        width = wav.getsampwidth()
        rate = wav.getframerate()
        frames = wav.getnframes()
        if wav.getcomptype() != "NONE":
            raise ValueError(
                f"compressed WAV is not supported: "
                f"{wav.getcomptype()}")
        if channels < 1 or rate <= 0 or frames <= 0:
            raise ValueError(
                f"empty or invalid WAV: channels={channels} "
                f"rate={rate} frames={frames}")
        if width not in (1, 2, 3, 4):
            raise ValueError(
                f"unsupported WAV sample width: {width} bytes")
        if frames * channels * width > 512_000_000:
            raise ValueError("WAV is too large to decode in memory")
        raw = wav.readframes(frames)
    frame_bytes = channels * width
    usable = len(raw) - (len(raw) % frame_bytes)
    if usable <= 0:
        raise ValueError("WAV contains no complete audio frames")
    raw = raw[:usable]
    if width == 1:
        signal = (np.frombuffer(raw, dtype=np.uint8)
                  .astype(np.float64) - 128.0) / 128.0
    elif width == 2:
        signal = (np.frombuffer(raw, dtype="<i2")
                  .astype(np.float64) / 32768.0)
    elif width == 3:
        triplets = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        values = (triplets[:, 0].astype(np.int32)
                  | (triplets[:, 1].astype(np.int32) << 8)
                  | (triplets[:, 2].astype(np.int32) << 16))
        values = np.where(values >= 1 << 23,
                          values - (1 << 24), values)
        signal = values.astype(np.float64) / 8388608.0
    else:
        signal = (np.frombuffer(raw, dtype="<i4")
                  .astype(np.float64) / 2147483648.0)
    if channels > 1:
        signal = signal.reshape(-1, channels).mean(axis=1)
    return np.ascontiguousarray(signal, dtype=np.float64), rate


def _versions():
    versions = {}
    try:
        import torch
        versions["torch"] = str(torch.__version__)
    except Exception:
        pass
    try:
        import torchaudio
        versions["torchaudio"] = str(torchaudio.__version__)
    except Exception:
        pass
    try:
        from importlib.metadata import version
        versions["beat_this"] = str(version("beat-this"))
    except Exception:
        pass
    return versions


def _make_tracker(cls, checkpoint, device):
    # Inspect the signature instead of catching TypeError:
    # a TypeError raised *inside* the constructor (broken
    # checkpoint etc.) was masked by the retry and surfaced
    # as a confusing second failure.
    import inspect
    try:
        params = inspect.signature(cls.__init__).parameters
    except (TypeError, ValueError):
        params = {}
    kwargs = {"checkpoint_path": checkpoint}
    if "device" in params:
        kwargs["device"] = device
    if "dbn" in params:
        kwargs["dbn"] = False
    return cls(**kwargs)


def _float_list(values, name):
    """[float, ...] from tracker output; clear error otherwise.

    A scalar/None/string from a broken tracker must become an
    ok:false payload, not a confusing crash mid-serialization,
    and NaN/inf must not leak into the JSON line (the parent
    json.loads would accept them and poison beat math)."""
    import math
    if values is None or isinstance(values, (str, bytes)):
        raise ValueError(f"{name} is not a sequence: {values!r}")
    try:
        items = list(values)
    except TypeError:
        raise ValueError(
            f"{name} is not a sequence: {values!r}") from None
    if len(items) > 1_000_000:
        raise ValueError(f"{name} is implausibly long")
    try:
        out = [float(t) for t in items
               if not isinstance(t, bool)]
    except (TypeError, ValueError, OverflowError):
        raise ValueError(
            f"{name} contains non-numeric times") from None
    if len(out) != len(items):
        raise ValueError(f"{name} contains boolean times")
    if not all(math.isfinite(t) for t in out):
        raise ValueError(f"{name} contains non-finite times")
    return out


def analyze(request):
    if not isinstance(request, dict):
        raise ValueError("request is not a JSON object")
    audio_path = request.get("audio_path")
    if not audio_path or not isinstance(audio_path, str):
        raise ValueError("audio_path is missing/not a string")
    checkpoint = request.get("checkpoint") or "final0"
    if not isinstance(checkpoint, str):
        checkpoint = str(checkpoint)
    checkpoint = checkpoint.strip()[:200] or "final0"
    device = request.get("device") or "cpu"
    if not isinstance(device, str):
        device = "cpu"
    device = device.strip().lower()
    if device not in ("cpu", "cuda", "auto", "mps") \
            and not device.startswith("cuda:"):
        device = "cpu"
    if device in ("auto", "cuda"):
        try:
            import torch
            device = "cuda" if torch.cuda.is_available() else "cpu"
        except Exception:
            device = "cpu"
    from beat_this import inference
    loader_error = None
    try:
        signal, rate = load_wav_signal(audio_path)
    except Exception as exc:  # not PCM WAV: try beat_this loaders
        loader_error = exc
        signal = rate = None
    if signal is not None and hasattr(inference, "Audio2Beats"):
        tracker = _make_tracker(
            inference.Audio2Beats, checkpoint, device)
        beats, downbeats = tracker(signal, rate)
    else:
        tracker = _make_tracker(
            inference.File2Beats, checkpoint, device)
        try:
            beats, downbeats = tracker(audio_path)
        except Exception as exc:
            if loader_error is not None:
                raise RuntimeError(
                    f"{exc} (own WAV loader: "
                    f"{type(loader_error).__name__}: "
                    f"{loader_error})") from exc
            raise
    return {
        "ok": True,
        "beats": _float_list(beats, "beats"),
        "downbeats": _float_list(downbeats, "downbeats"),
        "versions": _versions(),
    }


def main():
    real_stdout = sys.stdout
    # Reserve stdout for the single JSON response line.
    # pythonw has sys.stdout/sys.stderr = None; writing the
    # response there would crash, so sink chatter instead.
    sys.stdout = sys.stderr if sys.stderr is not None \
        else io.StringIO()
    try:
        # stdin may be a cp932 console/pipe on Windows; the
        # request JSON carries Japanese audio paths, so decode
        # UTF-8 explicitly (parent sets PYTHONIOENCODING=utf-8,
        # but do not rely on it alone).
        raw = sys.stdin.buffer.read() if hasattr(
            sys.stdin, "buffer") else sys.stdin.read()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        request = json.loads(raw)
        payload = analyze(request)
    except Exception as exc:  # report, never crash silently
        payload = {"ok": False,
                   "error": f"{type(exc).__name__}: {exc}"[:300]}
    try:
        # ensure_ascii (default) keeps the line pure ASCII, so
        # a cp932 stdout can never fail to encode it.
        if real_stdout is None:
            return 1
        real_stdout.write(
            json.dumps(payload, default=str) + "\n")
        real_stdout.flush()
    except Exception:
        return 1
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
