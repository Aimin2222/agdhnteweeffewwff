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
        versions["torch"] = torch.__version__
    except Exception:
        pass
    try:
        import torchaudio
        versions["torchaudio"] = torchaudio.__version__
    except Exception:
        pass
    try:
        from importlib.metadata import version
        versions["beat_this"] = version("beat-this")
    except Exception:
        pass
    return versions


def _make_tracker(cls, checkpoint, device):
    try:
        return cls(checkpoint_path=checkpoint,
                   device=device, dbn=False)
    except TypeError:
        return cls(checkpoint_path=checkpoint)


def analyze(request):
    audio_path = request["audio_path"]
    checkpoint = request.get("checkpoint") or "final0"
    device = request.get("device") or "cpu"
    if device in ("auto", "cuda"):
        import torch
        device = "cuda" if torch.cuda.is_available() else "cpu"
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
        "beats": [float(t) for t in beats],
        "downbeats": [float(t) for t in downbeats],
        "versions": _versions(),
    }


def main():
    real_stdout = sys.stdout
    # Reserve stdout for the single JSON response line.
    sys.stdout = sys.stderr
    try:
        request = json.loads(sys.stdin.read())
        payload = analyze(request)
    except Exception as exc:  # report, never crash silently
        payload = {"ok": False,
                   "error": f"{type(exc).__name__}: {exc}"[:300]}
    real_stdout.write(json.dumps(payload) + "\n")
    real_stdout.flush()
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
