"""Janetto reference frame library (fix89)."""
from __future__ import annotations

import json
import math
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
    # encoding/errors pinned: default locale codec on Japanese
    # Windows is cp932; ffprobe output must never raise
    # UnicodeDecodeError.  Missing ffprobe / hang / garbage or
    # non-finite output all fall back to 30s instead of crashing.
    try:
        p = subprocess.run(
            [str(ffprobe), "-v", "quiet", "-show_entries",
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


def _extract_frame(video, t, out_path, ffmpeg="ffmpeg"):
    try:
        t = float(t)
    except (TypeError, ValueError):
        t = 0.0
    if not math.isfinite(t) or t < 0:
        t = 0.0
    try:
        subprocess.run([
            str(ffmpeg), "-y", "-hide_banner", "-nostats",
            "-ss", f"{t:.3f}", "-i", str(video),
            "-frames:v", "1", "-q:v", "2", str(out_path),
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=60)
    except (OSError, subprocess.SubprocessError):
        # ffmpeg missing/hung: caller checks the output file.
        pass


def _classify_shot(video_name, idx, total):
    lower = str(video_name or "").lower()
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
    try:
        videos = sorted(
            list(REF_DIR.glob("*.mp4"))
            + list(REF_DIR.glob("*.mov"))
            + list(REF_DIR.glob("*.mkv")))
    except OSError:
        videos = []
    if not videos:
        print(f"No videos in {REF_DIR}/")
        return
    try:
        LIB_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {LIB_DIR}: {exc}")
        return
    manifest = {"categories": {}, "videos": []}
    for idx, video in enumerate(videos):
        duration = _probe_duration(video)
        video_cat = _classify_shot(video.name, idx, len(videos))
        for frac in SAMPLE_FRACTIONS.get(
                video_cat, SAMPLE_FRACTIONS["normal"]):
            t = duration * frac
            cat_dir = LIB_DIR / video_cat
            try:
                cat_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                continue
            out_path = cat_dir / (
                f"{video.stem}_{int(frac * 100):03d}.jpg")
            if not (out_path.is_file() and not force_rebuild):
                _extract_frame(video, t, out_path)
            # Already-extracted frames still belong in the
            # manifest; skipping them emptied the library on
            # every rebuild without --force.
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
    try:
        (LIB_DIR / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError as exc:
        print(f"Cannot write manifest: {exc}")
        return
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
        limit = max(0, int(limit))
    except (TypeError, ValueError):
        limit = 3
    try:
        manifest = json.loads(
            manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(manifest, dict):
        return []
    categories = manifest.get("categories")
    if not isinstance(categories, dict):
        return []
    rows = categories.get(category, [])
    if not isinstance(rows, list):
        return []
    paths = []
    for row in rows:
        # Skip individual broken rows instead of losing every
        # reference to one corrupt manifest entry.
        if not isinstance(row, dict):
            continue
        path = row.get("path")
        if not isinstance(path, str) or not path:
            continue
        try:
            if Path(path).is_file():
                paths.append(path)
        except OSError:
            continue
    return paths[:limit]


def shot_category(shot):
    if not isinstance(shot, dict):
        return "normal"
    if shot.get("is_finale"):
        return "finale"
    if shot.get("multi_kill"):
        return "multi_kill"
    if shot.get("skillshot"):
        return "skillshot"
    try:
        out_start = float(shot.get("output_start", 0))
    except (TypeError, ValueError):
        out_start = 0.0
    if not math.isfinite(out_start):
        out_start = 0.0
    if out_start < 1.0:
        return "opening"
    return "normal"


def status():
    manifest_path = LIB_DIR / "manifest.json"
    if not manifest_path.is_file():
        return {"ready": False, "categories": {}}
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return {"ready": False, "categories": {}}
    if not isinstance(m, dict) \
            or not isinstance(m.get("categories"), dict):
        return {"ready": False, "categories": {}}
    return {
        "ready": True,
        "categories": {
            cat: len(rows) if isinstance(rows, list) else 0
            for cat, rows in m["categories"].items()
        },
    }


def main():
    # Japanese paths in --status JSON must not crash a cp932
    # console; unencodable characters become '?'.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    if "--build" in sys.argv:
        build_library(force_rebuild="--force" in sys.argv)
    elif "--status" in sys.argv:
        print(json.dumps(status(), ensure_ascii=False, indent=2))
    else:
        print("Usage: python -m montage_studio.janetto_refs "
              "--build [--force] | --status")


if __name__ == "__main__":
    main()