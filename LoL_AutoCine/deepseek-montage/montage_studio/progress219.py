"""fix219+fix220: counted stage progress, visible outside.

fix219 (Aimin 2026-12-25): montage_56 stopped after ~86min
with no stage report.  9 counted stages, 5s heartbeat,
<output>.progress.json (atomic) + .progress.log.
% is completed/total stages only, never elapsed time.

fix220: also record WHERE it is waiting (waiting_for:
AI shot/attempt, filming shot, ffmpeg, critic...), inner
progress (shot 3/9), stage elapsed, last log time, and
failure/retry/warn events with attempt + reason, so an
outside reader sees the wait at a glance.  Stall warning
when no progress log arrives for stall_after_s (default
180s; an AI call is 35-58s, a filming shot ~90s).  The
warning is recorded, the process is NOT killed: killing
mid-filming/render leaves residue, and the reader (Aimin /
parent) decides.  waiting_for is inferred from the same
progress messages the pipeline already emits, so every
existing call site becomes visible without rewiring.
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path

STAGES = (
    "adapt",            # 1 music duration adapt
    "parallel_prep",    # 2 music analysis + replay parse + refs
    "ai_master",        # 3 local AI master plan
    "segment_planning", # 4 music segment + shot planning
    "ai_director",      # 5 per-version AI director
    "camera_solve",     # 6 camera keyframes
    "source_assign",    # 7 filming (Replay API) + source assign
    "render",           # 8 shot render + join + critic + mix
    "finalize",         # 9 direction JSON + result
)

_SHOT_RE = re.compile(r"shot-(\d{3})(?:/(\d+))?")
_ATTEMPT_RE = re.compile(r"attempt[= ](\d+)")
_EVENT_MARKS = (
    ("retry", ("RENDER-RETRY", "correction retry",
               "リトライ", "再質問", "RETRY", "problems=")),
    ("fail", ("AUTO_FAILED", "inference failed", "invalid after",
              "failed", "失敗", "中止")),
    ("warn", ("[WARN]", "WARN ", "DEADLINE", "CAMERA-GATE")),
)


def infer_waiting(msg, stage=None):
    """(waiting_for, sub_current, sub_total) from a log line."""
    text = str(msg or "")
    shot = _SHOT_RE.search(text)
    att = _ATTEMPT_RE.search(text)
    cur = int(shot.group(1)) if shot else None
    tot = int(shot.group(2)) if shot and shot.group(2) else None
    att_s = f" attempt={att.group(1)}" if att else ""
    shot_s = f" shot-{cur:03d}" if cur else ""
    if "AI-PROMPT" in text or "AI-MASTER" in text \
            or "asking" in text:
        return (f"AI待ち{shot_s}{att_s}", cur, tot)
    if "CRITIC" in text:
        return (f"critic待ち{shot_s}", cur, tot)
    if "FILM" in text or "撮影" in text:
        return (f"撮影待ち{shot_s}", cur, tot)
    if "RENDER" in text or "ffmpeg" in text.lower():
        return (f"ffmpeg/render待ち{shot_s}{att_s}", cur, tot)
    if "OLLAMA" in text:
        return (f"Ollama待ち{shot_s}{att_s}", cur, tot)
    if shot:
        return (f"{stage or '処理'}待ち{shot_s}{att_s}",
                cur, tot)
    return (None, None, None)


# fix221 stage budgets (seconds, warn-only): where the
# 20min target is spent.  Exceeding a budget records a
# budget_warn event once per stage; it never kills work
# mid-filming/render (residue).  A hard total budget is
# opt-in via MONTAGE_HARD_BUDGET_S (0 = off, default):
# killing a nearly-finished render to save minutes loses
# the whole video, so the reader decides from the warn.
STAGE_BUDGETS_S = {
    "adapt": 60, "parallel_prep": 180, "ai_master": 420,
    "segment_planning": 120, "ai_director": 300,
    "camera_solve": 120, "source_assign": 600,
    "render": 600, "finalize": 120,
}
TOTAL_BUDGET_S = 1500.0  # 25min warn line (target ~20)


def _env_float(name, default):
    try:
        return float(os.environ.get(name) or default)
    except (TypeError, ValueError):
        return float(default)


class StageProgress:
    def __init__(self, out_mp4, attempt=1, heartbeat_s=5.0,
                 stall_after_s=180.0, total_budget_s=None,
                 hard_budget_s=None):
        base = Path(str(out_mp4))
        self.json_path = base.with_suffix(".progress.json")
        self.log_path = base.with_suffix(".progress.log")
        env = os.environ.get("MONTAGE_PROGRESS_FILE")
        if env:
            self.json_path = Path(env)
            self.log_path = Path(env).with_suffix(".log")
        self.attempt = int(attempt or 1)
        self.heartbeat_s = float(heartbeat_s)
        self.stall_after_s = float(
            os.environ.get("MONTAGE_STALL_AFTER_S")
            or stall_after_s)
        self.t0 = time.monotonic()
        self.stage = None
        self.stage_t0 = self.t0
        self.completed = []
        self.last_message = ""
        self.last_log_mono = self.t0
        self.last_log_at = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.waiting_for = ""
        self.sub_current = None
        self.sub_total = None
        self.events = []
        self.stalled = False
        self._stall_reported = False
        self.status = "running"
        # fix221: identity + failure + budget + circuit.
        self.run_id = uuid.uuid4().hex[:12]
        self.pid = os.getpid()
        self.error = ""
        self.degraded = []
        self.total_budget_s = _env_float(
            "MONTAGE_TOTAL_BUDGET_S",
            TOTAL_BUDGET_S if total_budget_s is None
            else total_budget_s)
        self.hard_budget_s = _env_float(
            "MONTAGE_HARD_BUDGET_S",
            0.0 if hard_budget_s is None else hard_budget_s)
        self._budget_warned = set()
        self._error_sigs = {}
        self.circuit_open = False
        self.last_progress_at = self.last_log_at
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

    def _snapshot(self):
        total = len(STAGES)
        done = len(self.completed)
        now = time.monotonic()
        since_log = now - self.last_log_mono
        self.stalled = (self.status == "running"
                        and since_log > self.stall_after_s)
        return {
            "status": self.status,
            "stage": self.stage,
            "stage_index": (STAGES.index(self.stage) + 1
                            if self.stage in STAGES else None),
            "completed": done,
            "total": total,
            "percent": round(100.0 * done / total, 1),
            "percent_basis": f"{done}/{total} stages",
            "completed_stages": list(self.completed),
            "attempt": self.attempt,
            "elapsed_s": round(now - self.t0, 1),
            "stage_elapsed_s": round(now - self.stage_t0, 1),
            "waiting_for": self.waiting_for,
            "sub_progress": {
                "current": self.sub_current,
                "total": self.sub_total,
                "label": (f"{self.sub_current}/{self.sub_total}"
                          if self.sub_current and self.sub_total
                          else None)},
            "last_message": self.last_message[-300:],
            "last_log_at": self.last_log_at,
            "seconds_since_last_log": round(since_log, 1),
            "stalled": self.stalled,
            "stall_after_s": self.stall_after_s,
            "run_id": self.run_id,
            "pid": self.pid,
            "error": self.error,
            "degraded": list(self.degraded[-20:]),
            "last_progress_at": self.last_progress_at,
            "budget": {
                "total_s": self.total_budget_s,
                "hard_s": self.hard_budget_s or None,
                "remaining_s": round(
                    self.total_budget_s
                    - (now - self.t0), 1),
                "over_budget": bool(
                    self.total_budget_s
                    and now - self.t0 > self.total_budget_s),
                "stage_budget_s": STAGE_BUDGETS_S.get(
                    self.stage),
                "stage_over_budget": bool(
                    STAGE_BUDGETS_S.get(self.stage)
                    and now - self.stage_t0
                    > STAGE_BUDGETS_S[self.stage]),
            },
            "repeated_errors": {
                k: v for k, v in self._error_sigs.items()
                if v >= 2},
            "circuit_open": self.circuit_open,
            "events": list(self.events[-20:]),
            "progress_file": str(self.json_path),
            "log_file": str(self.log_path),
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }

    def _write(self, note=""):
        snap = self._snapshot()
        try:
            self.json_path.parent.mkdir(parents=True,
                                        exist_ok=True)
            tmp = self.json_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snap, ensure_ascii=False,
                                      indent=1),
                           encoding="utf-8")
            os.replace(tmp, self.json_path)
            with open(self.log_path, "a",
                      encoding="utf-8") as fh:
                fh.write(
                    f"{snap['updated_at']} stage={snap['stage']} "
                    f"{snap['completed']}/{snap['total']} "
                    f"({snap['percent']}%) attempt={self.attempt} "
                    f"elapsed={snap['elapsed_s']}s "
                    f"stage_elapsed={snap['stage_elapsed_s']}s "
                    f"waiting={self.waiting_for or '-'} "
                    f"sub={snap['sub_progress']['label'] or '-'} "
                    f"since_log={snap['seconds_since_last_log']}s"
                    f"{' STALLED' if snap['stalled'] else ''} "
                    f"{note} {self.last_message[-160:]}\n")
        except OSError:
            pass
        return snap

    def _record_event(self, kind, message, attempt=None):
        self.events.append({
            "kind": kind,
            "attempt": (self.attempt if attempt is None
                        else attempt),
            "stage": self.stage,
            "elapsed_s": round(time.monotonic() - self.t0, 1),
            "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "message": str(message)[-300:]})
        self.events = self.events[-50:]

    def start(self, stage, message=""):
        with self._lock:
            self.stage = stage
            self.stage_t0 = time.monotonic()
            self.waiting_for = f"{stage}開始"
            self.sub_current = self.sub_total = None
            if message:
                self.last_message = str(message)
            return self._write("START")

    def done(self, stage, message=""):
        with self._lock:
            if stage not in self.completed:
                self.completed.append(stage)
            if message:
                self.last_message = str(message)
            return self._write("DONE")

    def wait(self, waiting_for, current=None, total=None):
        with self._lock:
            self.waiting_for = str(waiting_for)
            if current is not None:
                self.sub_current = int(current)
            if total is not None:
                self.sub_total = int(total)
            return self._write("WAIT")

    def event(self, kind, message, attempt=None):
        with self._lock:
            self._record_event(kind, message, attempt)
            self.last_message = str(message)
            self.last_log_mono = time.monotonic()
            self.last_log_at = time.strftime(
                "%Y-%m-%dT%H:%M:%S")
            return self._write(f"EVENT:{kind}")

    def _check_budgets_locked(self):
        now = time.monotonic()
        stage_budget = STAGE_BUDGETS_S.get(self.stage)
        if stage_budget and now - self.stage_t0 \
                > stage_budget \
                and self.stage not in self._budget_warned:
            self._budget_warned.add(self.stage)
            self._record_event(
                "budget_warn",
                f"stage予算超過 stage={self.stage} "
                f"{now - self.stage_t0:.0f}s>{stage_budget}s "
                f"waiting={self.waiting_for}（自動停止しない）")
        if self.total_budget_s and now - self.t0 \
                > self.total_budget_s \
                and "total" not in self._budget_warned:
            self._budget_warned.add("total")
            self._record_event(
                "budget_warn",
                f"全体予算超過 {now - self.t0:.0f}s>"
                f"{self.total_budget_s:.0f}s "
                f"stage={self.stage} "
                f"waiting={self.waiting_for}（自動停止しない）")

    def note_error(self, signature, message=""):
        """Same-error circuit: 3rd identical failure opens
        the circuit (recorded; caller decides to stop)."""
        with self._lock:
            sig = hashlib.sha256(
                str(signature).encode(
                    "utf-8", "replace")).hexdigest()[:12]
            self._error_sigs[sig] = \
                self._error_sigs.get(sig, 0) + 1
            count = self._error_sigs[sig]
            if count >= 3 and not self.circuit_open:
                self.circuit_open = True
                self._record_event(
                    "circuit_open",
                    f"同一エラー{count}回 sig={sig} "
                    f"{str(message or signature)[-200:]}")
            return count

    def degraded_note(self, kind, message):
        """fix221/222: a fallback that changes the finished
        video is recorded, never silent."""
        with self._lock:
            entry = {"kind": str(kind),
                     "message": str(message)[-300:],
                     "stage": self.stage,
                     "elapsed_s": round(
                         time.monotonic() - self.t0, 1)}
            self.degraded.append(entry)
            self._record_event(
                "degraded",
                f"{kind}: {message}")
            return self._write("DEGRADED")

    def message(self, msg):
        with self._lock:
            text = str(msg)
            self.last_message = text
            self.last_log_mono = time.monotonic()
            self.last_log_at = time.strftime(
                "%Y-%m-%dT%H:%M:%S")
            self.last_progress_at = self.last_log_at
            self._stall_reported = False
            self._check_budgets_locked()
            waiting, cur, tot = infer_waiting(text, self.stage)
            if waiting:
                self.waiting_for = waiting
            if cur is not None:
                self.sub_current = cur
            if tot is not None:
                self.sub_total = tot
            for kind, marks in _EVENT_MARKS:
                if any(m in text for m in marks):
                    att = _ATTEMPT_RE.search(text)
                    self._record_event(
                        kind, text,
                        int(att.group(1)) if att else None)
                    if kind == "fail":
                        # signature without shot/attempt/
                        # numbers: same failure on another
                        # shot still counts as the same error
                        _sig_text = re.sub(
                            r"shot-\d+|attempt[= ]\d+|\d+\.\d+",
                            "", text)
                        _sig = hashlib.sha256(
                            _sig_text.encode(
                                "utf-8", "replace")
                        ).hexdigest()[:12]
                        self._error_sigs[_sig] = \
                            self._error_sigs.get(_sig, 0) + 1
                        if self._error_sigs[_sig] >= 3 \
                                and not self.circuit_open:
                            self.circuit_open = True
                            self._record_event(
                                "circuit_open",
                                "同一エラー"
                                f"{self._error_sigs[_sig]}回 "
                                f"sig={_sig} {text[-200:]}")
                    break
            return self._write("MSG")

    def finish(self, status="done", message=""):
        with self._lock:
            if self.status != "running":
                # already finished (success path then the
                # wrapper's finally): keep the first verdict
                return self._snapshot()
            self.status = status
            if message:
                self.last_message = str(message)
            if status != "done":
                self.error = str(message or status)[-500:]
                self._record_event("fail", message or status)
            snap = self._write("FINISH")
        self._stop.set()
        return snap

    def fail(self, error):
        return self.finish("failed", str(error))

    def heartbeat_start(self):
        def _beat():
            while not self._stop.wait(self.heartbeat_s):
                with self._lock:
                    snap = self._snapshot()
                    if snap["stalled"] \
                            and not self._stall_reported:
                        self._stall_reported = True
                        self._record_event(
                            "stall",
                            f"停滞警告: stage={self.stage} "
                            f"waiting={self.waiting_for} "
                            f"最終ログから"
                            f"{snap['seconds_since_last_log']}秒"
                            f"（閾値{self.stall_after_s}秒）。"
                            "自動停止はしない")
                        self._write("STALL-WARN")
                    else:
                        self._write("HEARTBEAT")
        self._thread = threading.Thread(
            target=_beat, daemon=True, name="progress220")
        self._thread.start()
        return self
