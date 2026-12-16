"""Janetto / lolnam reference frame library (fix89/fix101).

Reference videos OR still frames placed in janetto_refs/ are
turned into a categorized frame library the VLM critic compares
against.  Category comes from the filename prefix
(opening_/skillshot_/multi_kill_/finale_/normal_) when present.
The library is local-only: reference frames are never committed
to the public repo.  ensure_library() auto-builds on generation
so "未構築" no longer persists after frames are placed."""
from __future__ import annotations

import json
import math
import re
import subprocess
import sys
from pathlib import Path

# Anchored to the app folder, not the process CWD: launching
# the UI from a shortcut / another folder used to make the
# reference library silently disappear (and --build wrote it
# wherever the shell happened to be).
APP_ROOT = Path(__file__).resolve().parent.parent
REF_DIR = APP_ROOT / "janetto_refs"
LIB_DIR = APP_ROOT / "janetto_ref_library"
VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv")
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")
CATEGORIES = ("opening", "skillshot", "multi_kill", "finale",
              "normal")
FRAMES_PER_CATEGORY = 24  # fix102: 6 was too few (Aimin)
LIBRARY_VERSION = 2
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


def _collect_videos(ref_dir):
    # Suffix check is case-insensitive and de-duplicated:
    # Path.glob("*.mp4") misses .MP4 on some filesystems and
    # double-counts it on Windows if both patterns are used.
    try:
        entries = sorted(Path(ref_dir).iterdir())
    except OSError:
        return []
    videos, seen = [], set()
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        if entry.suffix.lower() not in VIDEO_SUFFIXES:
            continue
        key = entry.name.lower()
        if key in seen:
            continue
        seen.add(key)
        videos.append(entry)
    return videos


def _collect_images(ref_dir):
    try:
        entries = sorted(Path(ref_dir).iterdir())
    except OSError:
        return []
    out, seen = [], set()
    for entry in entries:
        try:
            if not entry.is_file():
                continue
        except OSError:
            continue
        if entry.suffix.lower() not in IMAGE_SUFFIXES:
            continue
        key = entry.name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def _image_category(name):
    lower = str(name or "").lower()
    for cat in CATEGORIES:
        if lower.startswith(cat + "_") or lower.startswith(cat + "-"):
            return cat
    return "normal"


def ensure_library(progress=None):
    """Auto-build when reference material exists but the library
    is missing/stale.  Returns status dict; never raises."""
    try:
        st = status()
        videos = _collect_videos(REF_DIR)
        images = _collect_images(REF_DIR)
        if not videos and not images:
            return st
        manifest = LIB_DIR / "manifest.json"
        newest = 0.0
        for f in videos + images:
            try:
                newest = max(newest, f.stat().st_mtime)
            except OSError:
                pass
        built_at = manifest.stat().st_mtime \
            if manifest.is_file() else 0.0
        _ver_ok = False
        try:
            _m = json.loads(manifest.read_text(encoding="utf-8"))
            _ver_ok = (_m.get("library_version") == LIBRARY_VERSION
                       and _m.get("frames_per_category")
                       == FRAMES_PER_CATEGORY)
        except Exception:
            _ver_ok = False
        if st.get("ready") and built_at >= newest and _ver_ok:
            return st
        if progress:
            progress("  [REFS] janetto/lolnam参照ライブラリを"
                     f"構築します (動画{len(videos)}本/"
                     f"フレーム{len(images)}枚)")
        build_library()
        return status()
    except Exception as exc:
        if progress:
            progress(f"  [REFS] 参照構築をスキップ: {exc}")
        return {"ready": False, "categories": {}}


def build_library(force_rebuild=False):
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    videos = _collect_videos(REF_DIR)
    images = _collect_images(REF_DIR)
    if not videos and not images:
        print(f"No videos or frames in {REF_DIR}/")
        return
    try:
        LIB_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Cannot create {LIB_DIR}: {exc}")
        return
    manifest = {"categories": {}, "videos": [],
                "library_version": LIBRARY_VERSION,
                "frames_per_category": FRAMES_PER_CATEGORY}
    used_names = set()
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
            stem = re.sub(r"[^0-9A-Za-z_.-]+", "_",
                          video.stem).strip("._-")[:80] or "ref"
            name = f"{stem}_{int(frac * 100):03d}.jpg"
            if (video_cat, name.lower()) in used_names:
                # Same stem from another extension/folder
                # would overwrite the earlier frame.
                name = f"{stem}_{idx}_{int(frac * 100):03d}.jpg"
            used_names.add((video_cat, name.lower()))
            out_path = cat_dir / name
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
    for image in images:
        cat = _image_category(image.name)
        cat_dir = LIB_DIR / cat
        try:
            cat_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        stem = re.sub(r"[^0-9A-Za-z_.-]+", "_",
                      image.stem).strip("._-")[:80] or "ref"
        name = f"{stem}.jpg"
        if (cat, name.lower()) in used_names:
            name = f"{stem}_img.jpg"
        used_names.add((cat, name.lower()))
        out_path = cat_dir / name
        if force_rebuild or not out_path.is_file():
            # normalize to jpg via ffmpeg when available; a plain
            # copy still works for the VLM when it is not
            _extract_frame(image, 0.0, out_path)
            if not out_path.is_file():
                try:
                    import shutil
                    shutil.copyfile(image, out_path)
                except OSError:
                    continue
        if out_path.is_file():
            manifest["categories"].setdefault(cat, []).append({
                "path": str(out_path),
                "source": image.name,
                "time_s": 0.0,
                "fraction": None,
            })
        manifest["videos"].append({
            "file": image.name, "duration_s": 0.0,
            "category": cat, "kind": "frame",
        })
    for cat, rows in manifest["categories"].items():
        if len(rows) > FRAMES_PER_CATEGORY:
            step = len(rows) / FRAMES_PER_CATEGORY
            keep = [rows[int(i * step)]
                    for i in range(FRAMES_PER_CATEGORY)]
            manifest["categories"][cat] = keep
    try:
        manifest_path = LIB_DIR / "manifest.json"
        tmp_path = manifest_path.with_name(
            manifest_path.name + ".tmp")
        tmp_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8")
        tmp_path.replace(manifest_path)
    except OSError as exc:
        print(f"Cannot write manifest: {exc}")
        return
    total = sum(len(v) for v in manifest["categories"].values())
    print(f"Built library: {total} frames across "
          f"{len(manifest['categories'])} categories.")
    for cat, rows in manifest["categories"].items():
        print(f"  {cat}: {len(rows)} frames")


def load_reference_paths(category, limit=3, offset=0):
    if not isinstance(category, str):
        return []
    manifest_path = LIB_DIR / "manifest.json"
    try:
        if not manifest_path.is_file():
            return []
    except OSError:
        return []
    try:
        limit = max(0, min(100, int(limit)))
    except (TypeError, ValueError, OverflowError):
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
        # Old manifests stored CWD-relative paths; resolve
        # those against the app folder (and the CWD) so the
        # library keeps working after the anchoring fix.
        candidates = [Path(path)]
        if not candidates[0].is_absolute():
            candidates.append(APP_ROOT / path)
        for candidate in candidates:
            try:
                if candidate.is_file():
                    paths.append(str(candidate))
                    break
            except OSError:
                continue
    if not paths or limit <= 0:
        return []
    # fix102: rotate by shot so every shot is not compared
    # against the identical first 3 frames.
    try:
        start = int(offset) % len(paths)
    except (TypeError, ValueError, OverflowError):
        start = 0
    rotated = paths[start:] + paths[:start]
    return rotated[:limit]


def shot_category(shot):
    if not isinstance(shot, dict):
        return "normal"
    if shot.get("is_finale"):
        return "finale"
    try:
        multi = int(shot.get("multi_kill_count", 1))
    except (TypeError, ValueError, OverflowError):
        multi = 1
    if shot.get("multi_kill") or multi >= 2:
        return "multi_kill"
    if shot.get("skillshot"):
        return "skillshot"
    try:
        out_start = float(shot.get("output_start", 0))
    except (TypeError, ValueError, OverflowError):
        out_start = 0.0
    if not math.isfinite(out_start):
        out_start = 0.0
    if out_start < 1.0:
        return "opening"
    return "normal"


def status():
    manifest_path = LIB_DIR / "manifest.json"
    try:
        if not manifest_path.is_file():
            return {"ready": False, "categories": {}}
    except OSError:
        return {"ready": False, "categories": {}}
    try:
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return {"ready": False, "categories": {}}
    if not isinstance(m, dict) \
            or not isinstance(m.get("categories"), dict):
        return {"ready": False, "categories": {}}
    categories = {
        cat: len(rows) if isinstance(rows, list) else 0
        for cat, rows in m["categories"].items()
    }
    # A manifest with zero frames is not a usable library;
    # reporting ready made the UI claim refs were available.
    return {"ready": any(categories.values()),
            "categories": categories}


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