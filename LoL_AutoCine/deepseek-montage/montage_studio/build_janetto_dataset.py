"""Build a janetto-style caption dataset for LoRA (fix88)."""
from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

REF_DIR = Path("janetto_refs")
OUT_JSONL = Path("janetto_captions.jsonl")
FRAMES_PER_VIDEO = 8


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
    except (TypeError, ValueError):
        n = FRAMES_PER_VIDEO
    if n <= 0:
        return []
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {out_dir}: {exc}")
        return []
    dur = _probe_duration(video)
    frames = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        fp = out_dir / f"{video.stem}_f{i:02d}.jpg"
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
    try:
        videos = list(REF_DIR.glob("*.mp4")) + \
            list(REF_DIR.glob("*.mov"))
    except OSError:
        videos = []
    if not videos:
        print(f"No videos in {REF_DIR}/.")
        return
    rows = []
    for v in videos:
        frames = extract_frames(v, Path("janetto_frames"))
        for fp in frames:
            rows.append({
                "image": str(fp),
                "caption": "",
                "prompt": (
                    "Describe this League of Legends montage "
                    "frame in janetto style. Mention camera "
                    "angle, color/LUT, visible effects, and "
                    "why it looks vivid or cinematic."),
            })
    try:
        OUT_JSONL.write_text(
            "\n".join(json.dumps(r, ensure_ascii=False)
                      for r in rows) + ("\n" if rows else ""),
            encoding="utf-8")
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
