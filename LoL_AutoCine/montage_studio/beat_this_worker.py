"""Beat This! worker: runs inside the isolated venv process.

Protocol: one JSON request on stdin
``{"audio_path": ..., "checkpoint": "final0", "device": "cpu"}``
and exactly one JSON line on stdout:
``{"ok": true, "beats": [...], "downbeats": [...],
  "versions": {...}}`` or ``{"ok": false, "error": "..."}``.

Everything else (torch warnings, checkpoint download progress) is
redirected to stderr so stdout stays machine-readable.  This
module is only ever imported by the venv Python created by
``beat_this_env``; the app process never imports torch.
"""
from __future__ import annotations

import json
import sys


def _versions():
    versions = {}
    try:
        import torch
        versions["torch"] = torch.__version__
    except Exception:
        pass
    try:
        from importlib.metadata import version
        versions["beat_this"] = version("beat-this")
    except Exception:
        pass
    return versions


def analyze(request):
    audio_path = request["audio_path"]
    checkpoint = request.get("checkpoint") or "final0"
    device = request.get("device") or "cpu"
    if device in ("auto", "cuda"):
        import torch
        device = "cuda" if torch.cuda.is_available() else "cpu"
    from beat_this.inference import File2Beats
    try:
        tracker = File2Beats(checkpoint_path=checkpoint,
                             device=device, dbn=False)
    except TypeError:
        tracker = File2Beats(checkpoint_path=checkpoint)
    beats, downbeats = tracker(audio_path)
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
