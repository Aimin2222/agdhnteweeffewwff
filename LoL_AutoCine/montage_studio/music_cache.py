"""Music-analysis cache (fix78).

Re-running production with the same song re-decoded the whole
file for the energy curve and re-ran Beat This! every time --
part of the 736.9s run on 2026-12-15 (1541 Kalista) was that
repeated analysis.  This cache stores, per music file identity
(resolved path + size + mtime) and analysis parameters:

- the whole-file energy curve used for section selection, and
- a successful Beat This! section analysis (beats / downbeats /
  bpm / confidence / section energy).

Only successful Beat This! results are cached: a heuristic
fallback (Beat This! missing/failed) must not stick after the
tool is installed.  Any cache read/write failure is a silent
miss -- the cache can never stop production.
MONTAGE_MUSIC_CACHE=0 disables it; MONTAGE_MUSIC_CACHE_DIR
overrides the directory (tests).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

SCHEMA = "AC_MONTAGE_MUSIC_CACHE_V1"


def cache_enabled():
    return os.environ.get(
        "MONTAGE_MUSIC_CACHE", "1").strip() not in ("0", "false", "no")


def cache_dir():
    override = os.environ.get("MONTAGE_MUSIC_CACHE_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".cache" / "montage_studio" / "music_analysis"


def _file_identity(path):
    p = Path(path)
    stat = p.stat()
    return {
        "path": str(p.resolve()),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
    }


def cache_key(path, kind, params):
    """Stable key for one analysis of one file version."""
    payload = {
        "schema": SCHEMA,
        "file": _file_identity(path),
        "kind": kind,
        "params": params,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cache_get(path, kind, params):
    """Cached dict for (file, kind, params), or None on any miss."""
    if not cache_enabled():
        return None
    try:
        entry = cache_dir() / f"{cache_key(path, kind, params)}.json"
        data = json.loads(entry.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA \
            or data.get("kind") != kind \
            or not isinstance(data.get("value"), dict):
        return None
    return data["value"]


def cache_put(path, kind, params, value):
    """Store value; returns True when written.  Never raises."""
    if not cache_enabled() or not isinstance(value, dict):
        return False
    try:
        directory = cache_dir()
        directory.mkdir(parents=True, exist_ok=True)
        entry = directory / f"{cache_key(path, kind, params)}.json"
        tmp = entry.with_suffix(".tmp")
        tmp.write_text(json.dumps(
            {"schema": SCHEMA, "kind": kind, "value": value},
            ensure_ascii=False), encoding="utf-8")
        tmp.replace(entry)
        return True
    except Exception:
        return False
