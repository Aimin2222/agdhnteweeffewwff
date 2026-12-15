"""Janetto reference frame library (fix89)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REF_DIR = Path("janetto_refs")
LIB_DIR = Path("janetto_ref_library")
FRAMES_PER_CATEGORY = 6
SAMPLE_FRACTIONS = {
    "opening":   [0.15, 0.45, 0.75, 0.90],
    "skillshot": [0.55, 0.68, 0.78, 0.88],
    "multi_kill": [0.50, 0.65, 0.78, 0.90],
    "finale":    [0.55, 0.70, 0.85, 0.95],
    "normal":    [0.45, 0.65, 0.80, 0.90],
}


def _probe_duration(video, ffprobe="ffprobe"):
    p = subprocess.run(
        [str(ffprobe), "-v", "quiet", "-show_entries",
         "format=duration", "-of", "csv=p=0", str(video)],
        capture_output=True, text=True)
    try:
        return float(p.stdout.strip())
    except ValueError:
        return 30.0


def _extract_frame(video, t, out_path, ffmpeg="ffmpeg"):
    subprocess.run([
        str(ffmpeg), "-y", "-hide_banner", "-nostats",
        "-ss", f"{t:.3f}", "-i", str(video),
        "-frames:v", "1", "-q:v", "2", str(out_path),
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=60)


def _classify_shot(video_name, idx, total):
    lower = video_name.lower()
    for cat in ("skillshot", "multi_kill", "multi", "finale",
                "opening", "normal"):
        if cat in lower:
            return "multi_kill" if cat == "multi" else cat
    if total == 1:
        return "normal"
    if idx == 0:
        return "opening"
    if idx == total - 1:
        return "finale"
    return "normal"


def build_library(force_rebuild=False):
    videos = sorted(
        list(REF_DIR.glob("*.mp4")) + list(REF_DIR.glob("*.mov")) +
        list(REF_DIR.glob("*.mkv")))
    if not videos:
        print(f"No videos in {REF_DIR}/")
        return
    LIB_DIR.mkdir(parents=True, exist_ok=True)
    manifest = {"categories": {}, "videos": []}
    for idx, video in enumerate(videos):
        duration = _probe_duration(video)
        video_cat = _classify_shot(video.name, idx, len(videos))
        for frac in SAMPLE_FRACTIONS.get(
                video_cat, SAMPLE_FRACTIONS["normal"]):
            t = duration * frac
            cat_dir = LIB_DIR / video_cat
            cat_dir.mkdir(parents=True, exist_ok=True)
            out_path = cat_dir / (
                f"{video.stem}_{int(frac * 100):03d}.jpg")
            if out_path.is_file() and not force_rebuild:
                continue
            _extract_frame(video, t, out_path)
            if out_path.is_file():
                manifest["categories"].setdefault(
                    video_cat, []).append({
                    "path": str(out_path),
                    "source": video.name,
                    "time_s": round(t, 2),
                    "fraction": frac,
                })
        manifest["videos"].append({
            "file": video.name,
            "duration_s": round(duration, 2),
            "category": video_cat,
        })
    for cat, rows in manifest["categories"].items():
        if len(rows) > FRAMES_PER_CATEGORY:
            step = len(rows) / FRAMES_PER_CATEGORY
            keep = [rows[int(i * step)]
                    for i in range(FRAMES_PER_CATEGORY)]
            manifest["categories"][cat] = keep
    (LIB_DIR / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8")
    total = sum(len(v) for v in manifest["categories"].values())
    print(f"Built library: {total} frames across "
          f"{len(manifest['categories'])} categories.")
    for cat, rows in manifest["categories"].items():
        print(f"  {cat}: {len(rows)} frames")


def load_reference_paths(category, limit=3):
    manifest_path = LIB_DIR / "manifest.json"
    if not manifest_path.is_file():
        return []
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"))
        rows = manifest.get("categories", {}).get(category, [])
        paths = [r["path"] for r in rows
                 if Path(r["path"]).is_file()]
        return paths[:limit]
    except Exception:
        return []


def shot_category(shot):
    if shot.get("is_finale"):
        return "finale"
    if shot.get("multi_kill"):
        return "multi_kill"
    if shot.get("skillshot"):
        return "skillshot"
    out_start = shot.get("output_start", 0)
    if out_start < 1.0:
        return "opening"
    return "normal"


def status():
    manifest_path = LIB_DIR / "manifest.json"
    if not manifest_path.is_file():
        return {"ready": False, "categories": {}}
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {
            "ready": True,
            "categories": {
                cat: len(rows)
                for cat, rows in m.get("categories", {}).items()
            },
        }
    except Exception:
        return {"ready": False, "categories": {}}


def main():
    if "--build" in sys.argv:
        build_library(force_rebuild="--force" in sys.argv)
    elif "--status" in sys.argv:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
    else:
        print("Usage: python -m montage_studio.janetto_refs "
              "--build [--force] | --status")


if __name__ == "__main__":
    main()