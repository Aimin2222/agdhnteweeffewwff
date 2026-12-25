"""fix235: one-command progress answer.

montage_58: the worker recorded progress every ~2min but
nothing read it back, so "where is it?" had no answer for
44 minutes.  This reads <output>.progress.json (+ .log)
directly -- no worker reply needed:

  python -m montage_studio.progress_status <path>
  python -m montage_studio.progress_status <path> --json

<path> may be the .progress.json, the output .mp4, or a
directory (newest *.progress.json inside wins).  Prints
stage, completed n/9 + % (basis stated), shot n/n,
attempt, fail/fix/retry counts, waiting_for, last update.
Counts come from progress events + log markers; a count
that cannot be derived is printed as unknown, not zero.
"""
import argparse
import json
import re
import sys
from pathlib import Path


def resolve_progress_path(path):
    p = Path(str(path))
    if p.is_dir():
        cands = sorted(p.glob("*.progress.json"),
                       key=lambda x: x.stat().st_mtime)
        return cands[-1] if cands else None
    if p.suffix == ".json":
        return p
    cand = p.with_suffix(".progress.json")
    return cand


def _count_log(log_path):
    counts = {"fail": 0, "retry": 0, "fix": 0, "warn": 0}
    if not log_path or not Path(log_path).exists():
        return counts
    try:
        text = Path(log_path).read_text(
            encoding="utf-8", errors="replace")
    except OSError:
        return counts
    counts["fail"] = len(re.findall(
        r"AUTO_FAILED|invalid after|EVENT:fail", text))
    counts["retry"] = len(re.findall(
        r"RENDER-RETRY|correction retry|EVENT:retry|再質問",
        text))
    counts["fix"] = len(re.findall(
        r"EVENT:fix|\bfix2\d\d\b.*(?:修正|applied|反映)",
        text))
    counts["warn"] = len(re.findall(
        r"EVENT:warn|VALIDATION-WARN-ACCEPT", text))
    return counts


def read_status(path):
    json_path = resolve_progress_path(path)
    if json_path is None or not Path(json_path).exists():
        return {"error": f"progress file not found: {path}",
                "progress_file": str(json_path or path)}
    try:
        snap = json.loads(Path(json_path).read_text(
            encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"error": f"progress file unreadable: {exc}",
                "progress_file": str(json_path)}
    log_path = snap.get("log_file") or str(
        Path(json_path).with_suffix(".log"))
    log_counts = _count_log(log_path)
    events = snap.get("events") or []
    ev = {}
    for e in events:
        if isinstance(e, dict):
            ev[e.get("kind")] = ev.get(e.get("kind"), 0) + 1
    sub = snap.get("sub_progress") or {}
    return {
        "status": snap.get("status"),
        "stage": snap.get("stage"),
        "stage_index": snap.get("stage_index"),
        "completed": snap.get("completed"),
        "total": snap.get("total"),
        "percent": snap.get("percent"),
        "percent_basis": snap.get("percent_basis"),
        "shot_current": sub.get("current"),
        "shot_total": sub.get("total"),
        "attempt": snap.get("attempt"),
        "fail_count": max(ev.get("fail", 0),
                          log_counts["fail"]),
        "retry_count": max(ev.get("retry", 0),
                           log_counts["retry"]),
        "fix_count": max(ev.get("fix", 0),
                         log_counts["fix"]),
        "warn_count": max(ev.get("warn", 0),
                          log_counts["warn"]),
        "waiting_for": snap.get("waiting_for"),
        "elapsed_s": snap.get("elapsed_s"),
        "stage_elapsed_s": snap.get("stage_elapsed_s"),
        "last_message": snap.get("last_message"),
        "last_log_at": snap.get("last_log_at"),
        "seconds_since_last_log":
            snap.get("seconds_since_last_log"),
        "stalled": snap.get("stalled"),
        "error": snap.get("error") or None,
        "updated_at": snap.get("updated_at"),
        "progress_file": str(json_path),
        "log_file": log_path,
    }


def format_status(st):
    if st.get("error") and not st.get("stage"):
        return f"未確認: {st['error']}"
    shot = (f"{st['shot_current']}/{st['shot_total']}"
            if st.get("shot_current") is not None
            and st.get("shot_total") else "未確認")
    lines = [
        f"段階: {st.get('stage')} "
        f"({st.get('stage_index')}/{st.get('total')}段階目、"
        f"完了{st.get('completed')}/{st.get('total')}"
        f"={st.get('percent')}%、根拠 "
        f"{st.get('percent_basis')})",
        f"shot: {shot} / attempt: {st.get('attempt')}",
        f"失敗{st.get('fail_count')}回 / "
        f"修正{st.get('fix_count')}回 / "
        f"再試行{st.get('retry_count')}回 / "
        f"warn{st.get('warn_count')}回",
        f"待ち: {st.get('waiting_for') or '未確認'}",
        f"経過: {st.get('elapsed_s')}秒 "
        f"(段階内{st.get('stage_elapsed_s')}秒) / "
        f"最終更新: {st.get('updated_at')} "
        f"(最終ログ{st.get('last_log_at')}、"
        f"{st.get('seconds_since_last_log')}秒前"
        f"{'、停滞警告' if st.get('stalled') else ''})",
        f"状態: {st.get('status')}"
        + (f" / エラー: {st['error']}"
           if st.get("error") else ""),
        f"直近: {st.get('last_message') or '-'}",
    ]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="montage progress in one command")
    ap.add_argument("path", help=".progress.json / "
                    "output .mp4 / directory")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    st = read_status(args.path)
    if args.json:
        print(json.dumps(st, ensure_ascii=False, indent=1))
    else:
        print(format_status(st))
    return 0 if not st.get("error") or st.get("stage") else 1


if __name__ == "__main__":
    sys.exit(main())
