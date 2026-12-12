"""Combined dor.gg + replay same-match verification (step 0/1).

Pure logic only: roster comparison, full ChampionKill comparison, a
measurement report, canonical-event selection and the combined export.
No tkinter, no replay API calls and no filming here.  The existing
live_capture.match_scan() check uses the same order-pairing / 0.5s
criteria as this verification (aligned 2026-12-11 after separate
scans of the same replay stopped filming on notation differences).

Canonical selection follows combined-dor-replay-design.md section 3.4,
with the branch measured on a real same-match pair (2026-12-11:
21 kills, order/killer/victim all equal, scan-dor time diff
-0.016..+0.178s, median +0.064s, assist sets equal).  Kills are
paired by sequence order (time order), never by event_id: the dor
ids are sequential while the scan ids are Live Client Data API
EventIDs (which also count non-kill events), so differing id spaces
are normal and are not a mismatch.

* exact (ids/order/participants equal, time diff <= 0.00002s, the
  match_scan tolerance): dor events are canonical, length is replaced
  by the scan length.  Id equality is required here so the strict
  match_scan id-set check can still pass at filming time;
* same match, measured range (count/order/killer/victim equal and
  every time diff <= 0.5s; assist-only differences included):
  scan events are canonical;
* anything else (count/order/killer/victim mismatch, or a time
  diff over 0.5s): no canonical source, combined production stops.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
from dataclasses import dataclass, field
from pathlib import Path

from core.players import norm as _player_norm
from .dor_flow import write_export
from .planner import PlanError, norm

EXPORT_SCHEMA = "AC_MONTAGE_EVENT_EXPORT_V1"
EXPORT_IDENTITY = "COMBINED_DOR_REPLAY_SAME_MATCH_VERIFIED"
EXACT_TIME_TOLERANCE = 0.00002
# Measured same-match range (2026-12-11): scan-dor diffs were
# -0.016..+0.178s.  0.5s leaves headroom without accepting a
# different match, whose kill times diverge by far more.
SAME_MATCH_TIME_TOLERANCE = 0.5
# fix39: shown before any scan/production when the roster already
# proves the loaded replay is a different match from the dor.gg
# folder, so the user is not left with a raw mismatch list after a
# long scan (measured 2026-12-12: 70-event scan, then mismatch).
DIFFERENT_MATCH_GUIDANCE = (
    "起動中のリプレイは dor.ggフォルダと別の試合です。"
    "正しいリプレイを開くか、リプレイファイルを選んでください")


def _champion_keys(player):
    keys = set()
    for value in (getattr(player, "champion", ""),
                  getattr(player, "raw_champion", ""),
                  getattr(player, "selection_name", "")):
        text = str(value or "").strip()
        if text.lower().startswith("game_character_displayname_"):
            text = text[len("game_character_displayname_"):]
        if _player_norm(text):
            keys.add(_player_norm(text))
    return keys


def _riot_key(player):
    riot = str(getattr(player, "riot_id", "") or "").strip()
    if "#" in riot:
        return norm(riot)
    name = str(getattr(player, "name", "") or "").strip()
    return norm(name)


@dataclass
class RosterReport:
    ok: bool = False
    mapping: dict = field(default_factory=dict)  # dor riot_id -> replay player
    mismatches: list = field(default_factory=list)

    def summary(self):
        if self.ok:
            return "選手10人一致"
        return "選手照合不一致：" + "／".join(self.mismatches[:5])

    def guidance(self):
        """Plain guidance for a different-match replay (fix39)."""
        if self.ok:
            return ""
        return DIFFERENT_MATCH_GUIDANCE + "（" + self.summary() + "）"


@dataclass
class EventReport:
    dor_count: int = 0
    scan_count: int = 0
    exact: bool = False
    minor: bool = False
    canonical: str | None = None  # "dor" / "scan" / None
    mismatches: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    subset: bool = False
    time_diffs: list = field(default_factory=list)
    assist_diff_ids: list = field(default_factory=list)
    dor_game_end: float | None = None
    full_clip_end: float | None = None
    scan_length: float | None = None

    @property
    def max_time_diff(self):
        return max(self.time_diffs) if self.time_diffs else None

    @property
    def median_time_diff(self):
        return statistics.median(self.time_diffs) if self.time_diffs else None

    @property
    def mean_signed_diff(self):
        return (statistics.fmean(self._signed_diffs)
                if getattr(self, "_signed_diffs", None) else None)

    _signed_diffs: list = field(default_factory=list, repr=False)

    def summary(self):
        parts = [f"キル dor{self.dor_count}件／スキャン{self.scan_count}件"]
        if self.max_time_diff is not None:
            parts.append(f"時刻差 最大{self.max_time_diff:.5f}秒"
                         f"／中央値{self.median_time_diff:.5f}秒")
        parts.append(f"アシスト差 {len(self.assist_diff_ids)}件")
        if self.dor_game_end is not None and self.scan_length is not None:
            parts.append(
                f"試合長差（リプレイ−GameEnd）"
                f"{self.scan_length - self.dor_game_end:+.3f}秒")
        if self.full_clip_end is not None and self.scan_length is not None:
            parts.append(
                f"Full終了差（リプレイ−Full）"
                f"{self.scan_length - self.full_clip_end:+.3f}秒")
        if self.exact:
            parts.append("完全一致（dorイベントを正本）")
        elif self.subset:
            parts.append("件数は違いますが少ない側は多い側に含まれます"
                         "（同じ試合として受け入れ、多い側を正本）")
        elif self.minor:
            parts.append("時刻の差は通常の範囲（スキャンイベントを正本）")
        elif self.mismatches:
            parts.append("不一致：" + "／".join(self.mismatches[:5]))
        return "／".join(parts)

    def to_dict(self):
        return {
            "dor_kill_count": self.dor_count,
            "scan_kill_count": self.scan_count,
            "exact": self.exact,
            "minor": self.minor,
            "canonical": self.canonical,
            "max_time_diff_seconds": self.max_time_diff,
            "median_time_diff_seconds": self.median_time_diff,
            "mean_signed_diff_seconds": self.mean_signed_diff,
            "assist_diff_event_ids": list(self.assist_diff_ids),
            "dor_game_end": self.dor_game_end,
            "full_clip_end": self.full_clip_end,
            "scan_length": self.scan_length,
            "mismatches": list(self.mismatches),
            "warnings": list(self.warnings),
            "subset": self.subset,
        }


@dataclass
class CombinedReport:
    roster: RosterReport
    events: EventReport | None = None

    @property
    def ok(self):
        return bool(self.roster.ok and self.events is not None
                    and self.events.canonical)

    @property
    def canonical(self):
        return self.events.canonical if self.events else None

    def summary(self):
        if self.events is None:
            return self.roster.summary()
        return self.roster.summary() + "／" + self.events.summary()

    def to_dict(self):
        return {
            "roster_ok": self.roster.ok,
            "roster_mismatches": list(self.roster.mismatches),
            "events": self.events.to_dict() if self.events else None,
            "canonical": self.canonical,
        }


def compare_rosters(dor_players, replay_players):
    """Strict 10-player roster comparison (design 3.3 stage 1).

    Every dor player must map uniquely to a replay player with the same
    name#tag, team and champion.  Name-only matches never pass.
    """
    report = RosterReport()
    dor_players = list(dor_players or [])
    replay_players = list(replay_players or [])
    if len(dor_players) != 10 or len(replay_players) != 10:
        report.mismatches.append(
            f"選手が10人ではありません"
            f"（dor{len(dor_players)}人／リプレイ{len(replay_players)}人）")
        return report
    by_riot = {}
    for player in replay_players:
        key = _riot_key(player)
        if not key or "#" not in str(player.riot_id or ""):
            report.mismatches.append(
                f"リプレイ側の名前#タグが読めません：{player.name}")
            continue
        if key in by_riot:
            report.mismatches.append(
                f"リプレイ側に同じ名前#タグが複数います：{player.riot_id}")
            continue
        by_riot[key] = player
    used = set()
    for dor in dor_players:
        key = _riot_key(dor)
        replay = by_riot.get(key)
        if replay is None:
            report.mismatches.append(
                f"リプレイにいません：{dor.riot_id}（{dor.champion}）")
            continue
        if id(replay) in used:
            report.mismatches.append(
                f"対応が重なっています：{dor.riot_id}")
            continue
        if dor.team != replay.team:
            report.mismatches.append(
                f"チームが違います：{dor.riot_id}")
            continue
        if not (_champion_keys(dor) & _champion_keys(replay)):
            report.mismatches.append(
                f"チャンピオンが違います：{dor.riot_id}"
                f"（dor:{dor.champion}／リプレイ:{replay.champion}）")
            continue
        used.add(id(replay))
        report.mapping[dor.riot_id] = replay
    report.ok = not report.mismatches and len(report.mapping) == 10
    if not report.ok:
        report.mapping = {}
    return report


def _normalize_rows(rows, label):
    out = []
    seen = set()
    for row in rows or []:
        if not isinstance(row, dict):
            raise PlanError(f"{label}のイベント形式が不正です")
        if "EventName" in row:
            if row.get("EventName") != "ChampionKill":
                continue
            row = {"event_id": row.get("EventID"),
                   "time": row.get("EventTime"),
                   "killer": row.get("KillerName"),
                   "victim": row.get("VictimName"),
                   "assisters": row.get("Assisters", [])}
        event_id = row.get("event_id")
        time = row.get("time")
        killer = row.get("killer")
        victim = row.get("victim")
        assisters = row.get("assisters", [])
        if (type(event_id) is not int or event_id < 0
                or event_id in seen
                or not isinstance(time, (int, float))
                or isinstance(time, bool) or not math.isfinite(time)
                or time < 0
                or not isinstance(killer, str) or not norm(killer)
                or not isinstance(victim, str) or not norm(victim)
                or not isinstance(assisters, list)
                or not all(isinstance(a, str) and norm(a)
                           for a in assisters)):
            raise PlanError(f"{label}のイベント形式が不正です")
        seen.add(event_id)
        out.append({"event_id": event_id, "time": float(time),
                    "killer": killer, "victim": victim,
                    "assisters": list(assisters)})
    return out



def _subset_match(smaller, larger):
    """Greedy order-preserving subsequence match.

    Every kill in ``smaller`` must match a distinct kill in
    ``larger`` in sequence order with the same killer/victim and a
    time difference within SAME_MATCH_TIME_TOLERANCE.  Returns the
    list of (smaller_row, larger_row) pairs, or None if any smaller
    kill has no counterpart.  Greedy earliest-match is exact for
    subsequence matching with pairwise predicates.
    """
    pairs = []
    index = 0
    for row in smaller:
        found = None
        while index < len(larger):
            other = larger[index]
            index += 1
            if (norm(row["killer"]) == norm(other["killer"])
                    and norm(row["victim"]) == norm(other["victim"])
                    and abs(other["time"] - row["time"])
                    <= SAME_MATCH_TIME_TOLERANCE):
                found = other
                break
            if other["time"] - row["time"] > SAME_MATCH_TIME_TOLERANCE:
                # Larger side has moved past this kill's window; no
                # later entry can match it (both sides time-ordered).
                return None
        if found is None:
            return None
        pairs.append((row, found))
    return pairs


def compare_events(dor_events, scan_events, *, dor_game_end=None,
                   full_clip_end=None, scan_length=None):
    """Full ChampionKill comparison (design 3.3 stage 2 / 3.4)."""
    dor = _normalize_rows(dor_events, "dor.gg")
    scan = _normalize_rows(scan_events, "リプレイスキャン")
    report = EventReport(
        dor_count=len(dor), scan_count=len(scan),
        dor_game_end=(float(dor_game_end)
                      if isinstance(dor_game_end, (int, float)) else None),
        full_clip_end=(float(full_clip_end)
                       if isinstance(full_clip_end, (int, float)) else None),
        scan_length=(float(scan_length)
                     if isinstance(scan_length, (int, float)) else None))
    if not dor or not scan:
        report.mismatches.append("キルイベントがありません")
        return report
    # Input order is the sequence order; do not sort, so a genuinely
    # reordered event list still fails verification.
    if len(dor) != len(scan):
        # Count mismatch alone is not proof of a different match:
        # dor.gg sometimes misses kills (measured 2026-12-11: dor 30
        # vs scan 33, max time diff 0.105s, roster identical).  Accept
        # when the smaller side is an order-preserving subset of the
        # larger side.  Evidence-strength floor: the smaller side
        # must cover at least half of the larger side (and at least
        # 3 kills), so a handful of coincidental matches in a
        # different match cannot pass; roster identity is checked
        # separately before this stage.
        smaller, larger = ((dor, scan) if len(dor) < len(scan)
                           else (scan, dor))
        smaller_label = "dor" if len(dor) < len(scan) else "スキャン"
        larger_label = "スキャン" if len(dor) < len(scan) else "dor"
        pairs = _subset_match(smaller, larger)
        if pairs is not None and len(smaller) >= max(
                3, (len(larger) + 1) // 2):
            for row, other in pairs:
                diff = other["time"] - row["time"]
                if smaller is dor:
                    report._signed_diffs.append(diff)
                else:
                    report._signed_diffs.append(-diff)
                report.time_diffs.append(abs(diff))
                if ({norm(a) for a in row["assisters"]}
                        != {norm(a) for a in other["assisters"]}):
                    report.assist_diff_ids.append(row["event_id"])
            report.subset = True
            report.minor = True
            report.canonical = "scan" if larger is scan else "dor"
            report.warnings.append(
                f"注意：キル件数が違います（dor{len(dor)}件／"
                f"スキャン{len(scan)}件）。{smaller_label}側の"
                f"{len(smaller)}件はすべて{larger_label}側に含まれて"
                f"いたため、同じ試合として受け入れました。"
                f"{larger_label}側の{len(larger)}件を正本にします"
                f"（{smaller_label}側に無い{len(larger)-len(smaller)}件も"
                "制作に使います）")
            return report
        report.mismatches.append(
            f"キル件数が違います（dor{len(dor)}件／スキャン{len(scan)}件）")
        if pairs is None:
            report.mismatches.append(
                "少ない側のキルに対応するキルが"
                "多い側に見つかりません")
        else:
            report.mismatches.append(
                "対応するキルが少なすぎて同じ試合と確認できません")
        # Still measure the overlapping prefix for the log.
        for row, other in zip(dor, scan):
            diff = other["time"] - row["time"]
            report._signed_diffs.append(diff)
            report.time_diffs.append(abs(diff))
        report.canonical = None
        return report
    # Pair by sequence order (time order), never by event_id: dor ids
    # are sequential, scan ids are API EventIDs that also count
    # non-kill events, so the id spaces normally differ (measured
    # 2026-12-11).  Pairing by id shifted every kill by one and
    # produced a false median time diff of 97s.
    participant_mismatch = False
    for index, (row, other) in enumerate(zip(dor, scan), start=1):
        diff = other["time"] - row["time"]
        report._signed_diffs.append(diff)
        report.time_diffs.append(abs(diff))
        if norm(row["killer"]) != norm(other["killer"]):
            participant_mismatch = True
            report.mismatches.append(
                f"{index}件目のキラーが違います")
        if norm(row["victim"]) != norm(other["victim"]):
            participant_mismatch = True
            report.mismatches.append(
                f"{index}件目の被害者が違います")
        if ({norm(a) for a in row["assisters"]}
                != {norm(a) for a in other["assisters"]}):
            report.assist_diff_ids.append(row["event_id"])
    structural_ok = not participant_mismatch
    ids_equal = ([r["event_id"] for r in dor]
                 == [r["event_id"] for r in scan])
    max_diff = report.max_time_diff or 0.0
    if structural_ok and ids_equal and not report.assist_diff_ids \
            and max_diff <= EXACT_TIME_TOLERANCE:
        report.exact = True
        report.canonical = "dor"
    elif structural_ok and max_diff <= SAME_MATCH_TIME_TOLERANCE:
        # Measured same-match range: scan events are canonical, so
        # the strict match_scan check runs on scan ids/times.
        report.minor = True
        report.canonical = "scan"
    else:
        if structural_ok and max_diff > SAME_MATCH_TIME_TOLERANCE:
            report.mismatches.append(
                f"時刻差が大きいです（最大{max_diff:.3f}秒）")
        report.canonical = None
    return report


def verify_same_match(dor_flow, replay_players, scan_result):
    """Roster + full-kill verification; returns a CombinedReport.

    scan_result must be a complete ScanResult.  An incomplete scan
    never verifies (design section 7).
    """
    roster = compare_rosters(dor_flow.players, replay_players)
    if not roster.ok:
        return CombinedReport(roster=roster)
    if scan_result is None or not getattr(scan_result, "complete", False):
        events = EventReport(
            dor_count=len(dor_flow.events),
            mismatches=["リプレイスキャンが完了していません"])
        return CombinedReport(roster=roster, events=events)
    events = compare_events(
        dor_flow.events, scan_result.events,
        dor_game_end=dor_flow.game_length,
        full_clip_end=dor_flow.full_clip_end,
        scan_length=scan_result.length)
    return CombinedReport(roster=roster, events=events)


def build_combined_export(dor_flow, scan_result, report):
    """Combined export for prepare() + match_scan (design 3.4).

    Canonical events with the scan length, so the existing strict
    match_scan length/event checks run unchanged.  The dor generated
    export is never overwritten; this is a separate dict/file.
    """
    if report is None or not report.ok:
        raise PlanError(
            "同じ試合の確認が通っていないため、両方使う制作はできません")
    if report.canonical == "dor":
        rows = [dict(r) for r in dor_flow.events]
    else:
        rows = _normalize_rows(scan_result.events, "リプレイスキャン")
    return {
        "schema": EXPORT_SCHEMA,
        "complete": True,
        "length": float(scan_result.length),
        "events": rows,
        "identity": EXPORT_IDENTITY,
        "source": "dor.gg+replay",
        "canonical_events": report.canonical,
        "recording_filename": Path(dor_flow.recording_path).name,
        "sync_offset_seconds": float(dor_flow.offset),
        "same_match_verification": report.to_dict(),
    }


def combined_export_path(recording_path):
    recording = Path(recording_path)
    return recording.with_name(recording.stem + ".combined-events.json")


def write_combined_export(export, dest):
    return write_export(export, dest)


def _file_stamp(path, content_hash=False):
    if not path:
        return None
    p = Path(path)
    try:
        stat = p.stat()
    except OSError:
        return (str(p), None, None, None) if content_hash else (str(p), None, None)
    if not content_hash:
        return (str(p), stat.st_size, stat.st_mtime_ns)
    # fix26-13: JSON identity is its CONTENT, not only path/size/
    # mtime -- dor.gg overwriting a same-size JSON in the same
    # folder (next match) must invalidate the verification even if
    # the timestamps happen to match. Streamed hash, so a large
    # export is fine; an unreadable file hashes as None, which
    # still differs from any readable content.
    digest = hashlib.sha256()
    try:
        with p.open("rb") as f:
            for block in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(block)
        content = digest.hexdigest()
    except OSError:
        content = None
    return (str(p), stat.st_size, stat.st_mtime_ns, content)


def combined_fingerprint(dor_flow, replay_flow, combined_export=None):
    """Identity of everything a verification report depends on.

    Any material/target/scan change changes the fingerprint, so a
    stale report can never authorize filming (design 3.6).
    """
    if dor_flow is None or not hasattr(dor_flow, "events"):
        raise PlanError("dor.gg の読み込み情報が不正です")
    scan = replay_flow.scan_result if replay_flow else None
    if scan is not None and (isinstance(scan.length,bool) or not isinstance(scan.length,(int,float)) or not math.isfinite(scan.length)
                             or scan.length < 0):
        raise PlanError("リプレイスキャンの長さが不正です")
    payload = {
        "recording": _file_stamp(dor_flow.recording_path),
        "total_events": _file_stamp(dor_flow.total_events_path,
                                    content_hash=True),
        "clip_events": _file_stamp(dor_flow.clip_events_path,
                                   content_hash=True),
        "combined_export": _file_stamp(combined_export,
                                       content_hash=True),
        "rofl": _file_stamp(replay_flow.rofl_path if replay_flow else None),
        "dor_target": (dor_flow.selected.riot_id
                       if dor_flow.selected else None),
        "replay_target": (replay_flow.selected.riot_id
                          if replay_flow and replay_flow.selected else None),
        "dor_events": [(r["event_id"], r["time"]) for r in dor_flow.events],
        "scan_length": scan.length if scan else None,
        "scan_events": ([(r["event_id"], r["time"]) for r in scan.events]
                        if scan else None),
    }
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CombinedState:
    """Verified combined-production state held by the GUI."""

    def __init__(self):
        self.report = None
        self.export = None
        self.export_path = None
        self.fingerprint = None

    def clear(self):
        self.report = None
        self.export = None
        self.export_path = None
        self.fingerprint = None

    @property
    def verified(self):
        return bool(self.report is not None and self.report.ok
                    and self.export_path)

    def store(self, report, export, export_path, fingerprint):
        self.report = report
        self.export = export
        self.export_path = str(export_path)
        self.fingerprint = fingerprint

    def is_current(self, dor_flow, replay_flow):
        if not self.verified:
            return False
        return self.fingerprint == combined_fingerprint(
            dor_flow, replay_flow, self.export_path)

    def ensure_capture_allowed(self, capture_scope, dor_flow, replay_flow):
        """Combined filming gate: verified + current + auto/first/all."""
        if capture_scope in (None, "", "off"):
            raise PlanError(
                "両方使う制作では3D撮影が必要です。"
                "撮影を auto（おまかせ）/ first / all にしてください")
        if capture_scope not in ("auto", "first", "all"):
            raise PlanError(
                "両方使う制作の撮影は auto（おまかせ）/ first / all "
                "にしてください")
        if not self.verified:
            raise PlanError(
                "同じ試合の確認が終わっていません。"
                "「同じ試合か確認」を押して、確認を通してから"
                "制作してください。録画だけの制作へは自動で切り替えません")
        if not self.is_current(dor_flow, replay_flow):
            raise PlanError(
                "素材または対象が変わったため、同じ試合の確認が"
                "無効になりました。もう一度「同じ試合か確認」を"
                "押してください")
