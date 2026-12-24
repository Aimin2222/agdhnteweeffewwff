"""fix206: killer/victim trajectory acquisition stabilization.

Evidence (2026-12-19 measured, montage_47/48/49 repeated): after long
AI inference the first Replay API trajectory sample intermittently
fails on one side only (killer HTTP timeout ~4s, victim OK seconds
later); AI target_focus_fallback=raise then aborts the whole
generation.  The AI fallback choice is NOT overridden here -- this
module only makes acquisition reliable so raise rarely triggers.

Program executes + safety only.  No presentation decisions.
Switches (old path coexists):
  MONTAGE_TRAJ_STABILIZE=0  -> caller uses legacy single-shot path
  MONTAGE_TRAJ_PREFLIGHT=0  -> skip preflight pre-sampling
  MONTAGE_TRAJ_CACHE_DIR    -> cache directory override
"""
import hashlib
import json
import math
import os
import random
import socket
import time
import urllib.error
from pathlib import Path

CACHE_VERSION = "fix206-v1"


def stabilize_enabled(env=None):
    env = os.environ if env is None else env
    return env.get("MONTAGE_TRAJ_STABILIZE", "1") != "0"


def preflight_enabled(env=None):
    env = os.environ if env is None else env
    return stabilize_enabled(env) and \
        env.get("MONTAGE_TRAJ_PREFLIGHT", "1") != "0"


def classify_error(exc):
    """timeout / empty / http / other -- for logs and retry policy."""
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, urllib.error.HTTPError):
        return "http"
    msg = str(exc).lower()
    if "timed out" in msg or "timeout" in msg or "タイムアウト" in msg:
        return "timeout"
    if ("不足" in msg or "empty" in msg or "no samples" in msg
            or "ありません" in msg or "確認できません" in msg):
        return "empty"
    if "http" in msg:
        return "http"
    return "other"


class RetryPolicy:
    """Exponential backoff with jitter, capped.  Deterministic when a
    seeded rng is injected (tests)."""

    def __init__(self, attempts=6, base_s=1.0, cap_s=20.0, rng=None):
        self.attempts = max(1, int(attempts))
        self.base_s = float(base_s)
        self.cap_s = float(cap_s)
        self.rng = rng if rng is not None else random.Random()

    def delay(self, attempt):
        """Delay before retry number `attempt` (1-based failure count)."""
        raw = min(self.cap_s, self.base_s * (2 ** (attempt - 1)))
        return raw * (0.5 + self.rng.random() * 0.5)


class TrajStats:
    def __init__(self):
        self.attempts = {"killer": 0, "victim": 0, "other": 0}
        self.timeouts = 0
        self.empties = 0
        self.http_errors = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.warmup_ok = None
        self.warmup_latency_s = None

    def summary(self):
        return (f"attempts={self.attempts} timeouts={self.timeouts} "
                f"empty={self.empties} http={self.http_errors} "
                f"cache_hits={self.cache_hits} "
                f"cache_misses={self.cache_misses} "
                f"warmup_ok={self.warmup_ok} "
                f"warmup_latency_s={self.warmup_latency_s}")


STATS = TrajStats()


def _valid_track(track):
    if not isinstance(track, (list, tuple)) or len(track) < 2:
        return False
    last_t = None
    for row in track:
        try:
            t, pos = row
            xyz = tuple(float(v) for v in pos)
        except Exception:
            return False
        if len(xyz) != 3 or not all(math.isfinite(v) for v in xyz):
            return False
        if last_t is not None and float(t) < last_t:
            return False
        last_t = float(t)
    return True


class TrajectoryCache:
    """Disk cache keyed by replay identity + name + window.

    A successful trajectory is reused across generation attempts so a
    retry does not re-roll the dice for already-obtained shots.
    Invalid/corrupt entries are treated as misses, never trusted.
    """

    def __init__(self, cache_dir=None, stats=None):
        if cache_dir is None:
            cache_dir = os.environ.get("MONTAGE_TRAJ_CACHE_DIR") or \
                str(Path.cwd() / ".montage_traj_cache")
        self.dir = Path(cache_dir)
        self.stats = stats if stats is not None else STATS

    def key(self, replay_id, name, start, end):
        raw = "|".join([CACHE_VERSION, str(replay_id or ""),
                        str(name or "").casefold(),
                        f"{float(start):.3f}", f"{float(end):.3f}"])
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _path(self, key):
        return self.dir / f"traj_{key}.json"

    def get(self, replay_id, name, start, end):
        path = self._path(self.key(replay_id, name, start, end))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            track = [(float(t), tuple(float(v) for v in pos))
                     for t, pos in data["track"]]
        except Exception:
            self.stats.cache_misses += 1
            return None
        if not _valid_track(track):
            self.stats.cache_misses += 1
            return None
        self.stats.cache_hits += 1
        return track

    def put(self, replay_id, name, start, end, track):
        if not _valid_track(track):
            return False
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self._path(self.key(replay_id, name, start, end))
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "version": CACHE_VERSION, "replay_id": str(replay_id or ""),
                "name": str(name or ""), "start": float(start),
                "end": float(end),
                "track": [[float(t), [float(v) for v in pos]]
                          for t, pos in track]}), encoding="utf-8")
            tmp.replace(path)
            return True
        except Exception:
            return False


def sample_with_retry(sample_fn, side="other", name="", progress=print,
                      policy=None, sleep=time.sleep, clock=time.monotonic,
                      stats=None):
    """Call sample_fn() until success or policy exhaustion.

    Retries timeout/empty/http/other alike (all observed failure
    modes are transient), logging side/attempt/kind/elapsed so the
    next generation reports numbers, not anecdotes.
    """
    policy = policy or RetryPolicy()
    stats = stats if stats is not None else STATS
    side_key = side if side in stats.attempts else "other"
    last_exc = None
    for attempt in range(1, policy.attempts + 1):
        stats.attempts[side_key] += 1
        t0 = clock()
        try:
            track = sample_fn()
            if not _valid_track(track):
                raise ValueError(
                    f"軌道サンプルが不足しています（{len(track or [])}点）")
            progress(f"  [TRAJ] side={side} name={name} "
                     f"attempt={attempt}/{policy.attempts} ok "
                     f"points={len(track)} elapsed_s={clock() - t0:.2f}")
            return track
        except Exception as exc:
            last_exc = exc
            kind = classify_error(exc)
            if kind == "timeout":
                stats.timeouts += 1
            elif kind == "empty":
                stats.empties += 1
            elif kind == "http":
                stats.http_errors += 1
            progress(f"  [TRAJ] side={side} name={name} "
                     f"attempt={attempt}/{policy.attempts} "
                     f"fail kind={kind} elapsed_s={clock() - t0:.2f} "
                     f"error={exc}")
            if attempt >= policy.attempts:
                break
            sleep(policy.delay(attempt))
    raise last_exc


def warm_up(http_fn, progress=print, attempts=5, sleep=time.sleep,
            clock=time.monotonic, stats=None):
    """Verify Replay API responsiveness before real sampling so the
    first sample is not cold after long AI inference.  Never raises:
    returns True/False and logs latency."""
    stats = stats if stats is not None else STATS
    for attempt in range(1, attempts + 1):
        t0 = clock()
        try:
            http_fn("GET", "/replay/playback", timeout=5.0)
            http_fn("GET", "/replay/render", timeout=5.0)
            latency = clock() - t0
            stats.warmup_ok = True
            stats.warmup_latency_s = round(latency, 3)
            progress(f"  [TRAJ] warmup ok attempt={attempt}/{attempts} "
                     f"latency_s={latency:.2f}")
            return True
        except Exception as exc:
            progress(f"  [TRAJ] warmup fail attempt={attempt}/{attempts} "
                     f"kind={classify_error(exc)} error={exc}")
            if attempt < attempts:
                sleep(min(8.0, 1.0 * (2 ** (attempt - 1))))
    stats.warmup_ok = False
    return False


def preflight(shots, sampler, progress=print, stats=None):
    """Pre-sample/cache every shot's killer+victim trajectories.

    sampler(name, start, end, side) -> track (already retry+cache
    wrapped by caller).  Collects failures instead of aborting on
    the first one, so the report shows all weak shots at once.
    Returns dict(ok=[shot_id...], failed=[(shot_id, side, error)...]).
    Sequential by design: parallel sampling against one Replay API
    is a timeout suspect; evidence shows sequential killer->victim
    already, so keep it sequential.
    """
    stats = stats if stats is not None else STATS
    ok, failed = [], []
    for shot in shots or []:
        if not isinstance(shot, dict):
            continue
        shot_id = shot.get("shot_id")
        start, end = float(shot["start"]), float(shot["end"])
        kill_ev = next((e for e in (shot.get("events") or [])
                        if isinstance(e, dict) and e.get("killer")), None)
        if not kill_ev:
            ok.append(shot_id)
            continue
        shot_ok = True
        killer, victim = kill_ev.get("killer"), kill_ev.get("victim")
        kt = kill_ev.get("time")
        kill_time = float(kt) if isinstance(kt, (int, float)) \
            else shot.get("anchor_time")
        # fix209: deterministic window pre-detection BEFORE any
        # capture call.  Inverted / after-kill windows (attempt3/4
        # victim 1087.525..1083.937) fail here in milliseconds,
        # not after filming retries + AI raise abort.
        try:
            from .stabilize209 import validate_window as _vw
        except Exception:
            try:
                from stabilize209 import validate_window as _vw
            except Exception:
                _vw = None
        for side, name, s_end in (
                ("killer", killer, end),
                ("victim", victim,
                 min(end, kill_time + 2.5) if kill_time is not None
                 else end)):
            if not name:
                # fix210: a kill shot without killer/victim
                # name is a preflight failure, not a skip.
                shot_ok = False
                failed.append((shot_id, side, "name_missing"))
                progress(f"  [TRAJ-PREFLIGHT] {shot_id} "
                         f"side={side} NAME-MISSING")
                continue
            if _vw is not None:
                _wp = _vw(start, s_end, kill_time, side=side)
                if _wp:
                    shot_ok = False
                    failed.append((shot_id, side,
                                   "window_invalid:" + ",".join(_wp)))
                    progress(f"  [TRAJ-PREFLIGHT] {shot_id} "
                             f"side={side} WINDOW-INVALID {_wp}")
                    continue
            try:
                _track = sampler(name, start, s_end, side)
                # fix210: insufficient samples = failure here,
                # not a mid-filming one-side abort.
                _n = len(_track) if isinstance(
                    _track, (list, tuple)) else 0
                _span = max(0.1, s_end - start)
                if _n < 2:
                    shot_ok = False
                    failed.append(
                        (shot_id, side,
                         f"insufficient_samples:{_n}"))
                    progress(
                        f"  [TRAJ-PREFLIGHT] {shot_id} "
                        f"side={side} INSUFFICIENT "
                        f"samples={_n} span={_span:.1f}s")
            except Exception as exc:
                shot_ok = False
                failed.append((shot_id, side, str(exc)))
                progress(f"  [TRAJ-PREFLIGHT] {shot_id} side={side} "
                         f"FAILED kind={classify_error(exc)} error={exc}")
        if shot_ok:
            ok.append(shot_id)
    progress(f"  [TRAJ-PREFLIGHT] ok={len(ok)} failed={len(failed)} "
             f"{stats.summary()}")
    return {"ok": ok, "failed": failed}
