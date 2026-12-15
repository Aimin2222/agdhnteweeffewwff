"""Build a janetto-style caption dataset for LoRA (fix88)."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

REF_DIR = Path("janetto_refs")
OUT_JSONL = Path("janetto_captions.jsonl")
FRAMES_PER_VIDEO = 8


def extract_frames(video, out_dir, n=8):
    out_dir.mkdir(parents=True, exist_ok=True)
    p = subprocess.run(
        ["ffprobe", "-v", "quiet", "-show_entries",
         "format=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True)
    try:
        dur = float(p.stdout.strip())
    except ValueError:
        dur = 30.0
    frames = []
    for i in range(n):
        t = dur * (i + 0.5) / n
        fp = out_dir / f"{video.stem}_f{i:02d}.jpg"
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-nostats",
            "-ss", f"{t:.2f}", "-i", str(video),
            "-frames:v", "1", "-q:v", "3", str(fp),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if fp.is_file():
            frames.append(fp)
    return frames


def build_template():
    videos = list(REF_DIR.glob("*.mp4")) + \
        list(REF_DIR.glob("*.mov"))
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
    OUT_JSONL.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False)
                  for r in rows) + "\n",
        encoding="utf-8")
    print(f"Wrote {len(rows)} rows to {OUT_JSONL}.")
    print("EDIT captions before training.")
    print("Example: 'Skillshot kill, sun LUT, gold overlay, "
          "bloom on VFX, 0.42x slow, camera push-in 2 deg/s, "
          "SKILLSHOT text gold 72px, high vividness.'")


if __name__ == "__main__":
    build_template()