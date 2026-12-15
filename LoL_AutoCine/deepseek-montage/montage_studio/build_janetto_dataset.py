"""Build a janetto-style caption dataset for LoRA (fix88)."""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import Path

# Anchored to the app folder (not the CWD) so running from
# a shortcut/another folder still finds janetto_refs/.
APP_ROOT = Path(__file__).resolve().parent.parent
REF_DIR = APP_ROOT / "janetto_refs"
OUT_JSONL = APP_ROOT / "janetto_captions.jsonl"
FRAMES_DIR = APP_ROOT / "janetto_frames"
FRAMES_PER_VIDEO = 8
VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv")


def _probe_duration(video):
    """ffprobe duration in seconds; 30.0 on any failure.

    encoding/errors are pinned: on Japanese Windows the default
    locale codec is cp932 and ffprobe output (or a Japanese file
    path echoed in it) must never raise UnicodeDecodeError.
    A missing ffprobe (FileNotFoundError) or a hang (timeout)
    also falls back instead of crashing the whole build."""
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries",
             "format=duration", "-of", "csv=p=0", str(video)],
            capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60)
        dur = float((p.stdout or "").strip())
    except (OSError, subprocess.SubprocessError,
            TypeError, ValueError):
        return 30.0
    if not math.isfinite(dur) or dur <= 0:
        return 30.0
    return dur


def extract_frames(video, out_dir, n=8):
    try:
        video = Path(video)
        out_dir = Path(out_dir)
    except (TypeError, ValueError):
        return []
    try:
        n = int(n)
    except (TypeError, ValueError, OverflowError):
        n = FRAMES_PER_VIDEO
    # Cap: an unbounded n looped ffmpeg calls forever.
    n = max(0, min(64, n))
    if n <= 0:
        return []
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {out_dir}: {exc}")
        return []
    dur = _probe_duration(video)
    stem = re.sub(r"[^0-9A-Za-z_.-]+", "_",
                  video.stem).strip("._-")[:80] or "ref"
    frames = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        fp = out_dir / f"{stem}_f{i:02d}.jpg"
        try:
            subprocess.run([
                "ffmpeg", "-y", "-hide_banner", "-nostats",
                "-ss", f"{t:.2f}", "-i", str(video),
                "-frames:v", "1", "-q:v", "3", str(fp),
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=120)
        except (OSError, subprocess.SubprocessError):
            # ffmpeg missing/hung: no frames from this video,
            # but the rest of the dataset build continues.
            break
        if fp.is_file():
            frames.append(fp)
    return frames


def build_template():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    try:
        videos = [p for p in sorted(REF_DIR.iterdir())
                  if p.is_file()
                  and p.suffix.lower() in VIDEO_SUFFIXES]
    except OSError:
        videos = []
    if not videos:
        print(f"No videos in {REF_DIR}/.")
        return
    rows = []
    for v in videos:
        frames = extract_frames(v, FRAMES_DIR)
        for fp in frames:
            rows.append({
                # Relative on purpose: the jsonl + frames are
                # uploaded to Colab, where an absolute Windows
                # path would not resolve.
                "image": f"janetto_frames/{fp.name}",
                "caption": "",
                "prompt": (
                    "Describe this League of Legends montage "
                    "frame in janetto style. Mention camera "
                    "angle, color/LUT, visible effects, and "
                    "why it looks vivid or cinematic."),
            })
    try:
        tmp_out = OUT_JSONL.with_name(OUT_JSONL.name + ".tmp")
        tmp_out.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False)
                      for r in rows) + ("\n" if rows else ""),
            encoding="utf-8")
        tmp_out.replace(OUT_JSONL)
    except OSError as exc:
        print(f"Cannot write {OUT_JSONL}: {exc}")
        return
    print(f"Wrote {len(rows)} rows to {OUT_JSONL}.")
    print("EDIT captions before training.")
    print("Example: 'Skillshot kill, sun LUT, gold overlay, "
          "bloom on VFX, 0.42x slow, camera push-in 2 deg/s, "
          "SKILLSHOT text gold 72px, high vividness.'")


if __name__ == "__main__":
    build_template()
