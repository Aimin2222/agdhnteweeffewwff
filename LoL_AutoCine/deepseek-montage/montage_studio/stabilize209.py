"""fix209: deterministic pre-detection for montage_49 failure classes.

DeepSeek round1 (2026-12-24) P0: window inversion, chunk context
identity, SAR/probe completeness, concat/xfade pre-assert, AI prompt
hash duplicate ban + corrective feedback, failure fence.

Program executes + safety only; AI still chooses all presentation
(including which fx_* satisfies fx_min).  Pure functions, no I/O
except hashing, so every invariant is unit-testable in minutes
instead of surfacing after a 30-50min generation.
"""
import hashlib
import json


# ---------- trajectory window invariants ----------

def validate_window(start, end, kill_time=None, side="other"):
    """Problems for one sampling window.  Empty list = valid.

    montage_49 attempt4: victim window 1087.525..1083.937
    (start > end) deterministically yielded 0 points and the
    AI raise fallback aborted the whole generation.  That must
    be detected BEFORE any capture call.
    """
    problems = []
    try:
        s, e = float(start), float(end)
    except (TypeError, ValueError):
        return [f"{side}:window_not_numeric:{start!r}..{end!r}"]
    if not e > s:
        problems.append(f"{side}:window_inverted:{s:.3f}..{e:.3f}")
    if kill_time is not None:
        try:
            k = float(kill_time)
        except (TypeError, ValueError):
            problems.append(f"{side}:kill_time_not_numeric:{kill_time!r}")
        else:
            # Victim window may end at kill+2.5 (death), killer
            # window spans the shot; both must contain the kill
            # or start before it.  A window entirely after the
            # kill (chunk3 start 1087.533 > kill+2.5 1083.937)
            # can never contain the victim.
            if s > k + 2.5:
                problems.append(
                    f"{side}:window_after_kill:start={s:.3f}"
                    f">kill+2.5={k + 2.5:.3f}")
            if e < k:
                problems.append(
                    f"{side}:window_before_kill:end={e:.3f}"
                    f"<kill={k:.3f}")
    return problems


def shot_window_problems(shot):
    """All window invariants for one shot dict (preflight use)."""
    if not isinstance(shot, dict):
        return ["shot_not_dict"]
    try:
        start, end = float(shot["start"]), float(shot["end"])
    except (KeyError, TypeError, ValueError):
        return ["shot_window_not_numeric"]
    problems = validate_window(start, end, side="shot")
    kill_ev = next((e for e in (shot.get("events") or [])
                    if isinstance(e, dict) and e.get("killer")), None)
    if kill_ev:
        kt = kill_ev.get("time")
        kill_time = float(kt) if isinstance(kt, (int, float)) \
            else shot.get("anchor_time")
        if kill_time is not None:
            if not (start <= float(kill_time) <= end):
                problems.append(
                    f"kill_outside_shot:kill={float(kill_time):.3f}"
                    f" shot={start:.3f}..{end:.3f}")
            victim_end = min(end, float(kill_time) + 2.5)
            problems += validate_window(
                start, victim_end, kill_time, side="victim")
            problems += validate_window(
                start, end, kill_time, side="killer")
    return problems


# ---------- chunk context identity / continuity ----------

def chunk_context_problems(bounds, contexts):
    """bounds: [t0..tn] chunk edges; contexts: per-chunk dicts
    with killer/victim/kill_time (or None when not shared).

    Invariants: edges strictly increasing, adjacent gap within
    -0.5..0.5s of the shared edge (continuity), and every chunk
    carries the SAME kill context identity (fix207)."""
    problems = []
    bounds = [float(b) for b in (bounds or [])]
    for i in range(len(bounds) - 1):
        if not bounds[i + 1] > bounds[i]:
            problems.append(
                f"chunk{i}:bounds_inverted:"
                f"{bounds[i]:.3f}..{bounds[i + 1]:.3f}")
    ctxs = [c for c in (contexts or []) if isinstance(c, dict)]
    # fix210: missing shared context is itself a problem
    # (empty contexts used to pass silently).
    _expected = max(0, len(bounds) - 1)
    if len(ctxs) != _expected or \
            len(ctxs) != len(contexts or []):
        problems.append(
            f"chunk_context_missing:{len(ctxs)}/{_expected}")
    if ctxs:
        first = ctxs[0]
        for i, ctx in enumerate(ctxs[1:], 1):
            for field in ("killer", "victim", "kill_time", "ctx_id"):
                if ctx.get(field) != first.get(field):
                    problems.append(
                        f"chunk{i}:context_mismatch:{field}:"
                        f"{ctx.get(field)!r}!={first.get(field)!r}")
    return problems


def chunk_gap_problems(spans):
    """spans: [(start,end),...] filmed chunk spans; adjacent
    gap must be within -0.5..0.5s (no hole, no big overlap)."""
    problems = []
    spans = [(float(s), float(e)) for s, e in (spans or [])]
    for i in range(len(spans) - 1):
        gap = spans[i + 1][0] - spans[i][1]
        if not (-0.5 <= gap <= 0.5):
            problems.append(f"chunk{i}:gap={gap:.3f}s")
    return problems


# ---------- probe / SAR completeness ----------

PROBE_FIELDS = ("width", "height", "pix_fmt", "fps", "time_base")


def probe_mismatch_problems(infos):
    """infos: ffprobe-derived dicts (width/height/pix_fmt/fps/
    time_base/sar).  Every input must have sar == '1:1' after
    normalization and matching geometry; mismatch count must be
    0 before concat/xfade runs (attempt6: SAR 800:801 vs
    8012800:8023617, ffmpeg -22 frame=0)."""
    problems = []
    infos = list(infos or [])
    if not infos:
        return ["probe:no_inputs"]
    ref = infos[0] or {}
    for i, info in enumerate(infos):
        if not isinstance(info, dict) or not info:
            problems.append(f"in{i}:probe_missing")
            continue
        sar = str(info.get("sar") or "")
        if sar not in ("1:1", "1/1"):
            problems.append(f"in{i}:sar={sar or 'missing'}!=1:1")
        for field in PROBE_FIELDS:
            if info.get(field) is None:
                problems.append(f"in{i}:{field}_missing")
            elif i and ref.get(field) is not None \
                    and info.get(field) != ref.get(field):
                problems.append(
                    f"in{i}:{field}={info.get(field)!r}"
                    f"!=in0:{ref.get(field)!r}")
    return problems


# ---------- AI prompt hash guard + corrective feedback ----------

def prompt_hash(prompt):
    return hashlib.sha256(
        str(prompt or "").encode("utf-8")).hexdigest()[:16]


class PromptGuard:
    """Identical consecutive prompts are banned (attempt5: same
    14948-char prompt x4, same fx_min failure x4).  A duplicate
    hash means the correction carried no new information; abort
    to replan instead of burning inference."""

    def __init__(self):
        self.seen = []

    def check(self, prompt):
        h = prompt_hash(prompt)
        # fix210: any repeat in this correction loop (A->B->A
        # included) carries no new information.
        duplicate = h in self.seen
        self.seen.append(h)
        return h, duplicate


def corrective_suffix(problems, prev_output=None, eligible_ids=None,
                      attempt=1):
    """Correction text that CHANGES every attempt: validation
    errors verbatim, previous answer's techniques, eligible fx
    ids as enum, and an escalation line keyed by attempt number.
    The AI still chooses; program never picks the fx."""
    lines = ["", "# 訂正（fix209）",
             f"再質問{attempt}回目。前回の回答は検証で不合格: "
             + ", ".join(str(p) for p in (problems or [])[:16])]
    if isinstance(prev_output, dict):
        tech = prev_output.get("techniques")
        if tech:
            lines.append(
                f"前回のtechniques={tech!r} は不合格だった。"
                "同じ組み合わせを繰り返さないこと。")
    if eligible_ids:
        lines.append(
            "不足条件を満たせるfx_*候補（この中からAIが選ぶ）: "
            + ", ".join(str(x) for x in eligible_ids))
    if attempt >= 2:
        lines.append(
            "同じ不足が続いている。候補の中から必ず1個を"
            "techniquesに含め、他は前回と変えること。")
    if attempt >= 3:
        lines.append(
            "これが最後の訂正機会。不足条件を満たさない回答は"
            "全体再計画になる。")
    return "\n".join(lines)


# ---------- failure fence (generation numbers) ----------

class GenerationFence:
    """Stale failures must not overwrite newer successes.

    Each filming/render attempt for a shot carries a generation
    number; only the newest generation's result stands.  A late
    failure from generation g is ignored once generation > g
    has succeeded (parallel prerender propagation class)."""

    def __init__(self):
        self._state = {}  # shot_id -> (generation, ok, detail)

    def record(self, shot_id, generation, ok, detail=""):
        cur = self._state.get(shot_id)
        if cur is not None:
            cur_gen, cur_ok, _ = cur
            if generation < cur_gen:
                return False  # stale, fenced out
            if generation == cur_gen and cur_ok and not ok:
                return False  # success stands within generation
        self._state[shot_id] = (int(generation), bool(ok), detail)
        return True

    def status(self, shot_id):
        return self._state.get(shot_id)

    def failed_shots(self):
        return [sid for sid, (_, ok, _) in self._state.items()
                if not ok]


# ---------- checkpoint cache key ----------

def cache_key(inputs):
    """Hash of ALL determining inputs (model/prompt/temperature/
    seed/replay, ai_plan hash, chunk ctx hash, filter graph,
    codec, pix_fmt...).  Caller must include every input that
    can change the output; header meta is verified on load by
    comparing the stored inputs dict to this key's inputs."""
    raw = json.dumps(inputs or {}, sort_keys=True,
                     ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def cache_header_ok(header, inputs):
    if not isinstance(header, dict):
        return False
    return header.get("key") == cache_key(inputs) \
        and header.get("inputs") == (inputs or {})
