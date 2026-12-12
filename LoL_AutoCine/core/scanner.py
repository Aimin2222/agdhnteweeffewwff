# -*- coding: utf-8 -*-
"""全編スキャン: リプレイを倍速で最後まで流し、固定プレイヤーのキルだけを集める。

Replay中の /liveclientdata/eventdata は「現在の再生時刻までのイベント」しか返さない。
そのため手動操作なしで終端まで自動再生しながらイベントを回収し、最後に終端で最終取得する。

終端処理は試験版から意図的に変えている (2026-12-11 実機でクライアントごと
落ちた対策): 試験版は8倍速のまま終端判定し、seek(length-0.5) 後も再生が
続いたまま終端へ到達してリプレイが終了し得た。こちらは終端に近づいたら
1倍速へ落とし、終端到達前に必ず一時停止してから、停止状態で終端付近へ
seek して最終イベントを取得する。再生状態のまま終端へは進まない。

開始処理も安全側に倒している (2026-12-11 実機で読み込み直後のスキャン中に
接続が切れた対策): 読み込み直後はクライアント側でリプレイの初期化が
終わっていない可能性があり、seek(0) と8倍速をいきなり送るのは避ける。
seeking が終わるまで待ち、一時停止してから seek(0) し、最初は2倍速で
流して試合時間10秒を過ぎてから scan_speed へ上げる。スキャン時間への
影響は、最初の10秒分が 10/2 - 10/8 = 約3.8秒増えるだけである。
"""
from __future__ import annotations
import json
import math
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Callable, Optional

from .players import Player, is_player_name
from .replay_api import ReplayAPI, ReplayApiError


@dataclass
class Kill:
    event_id: int
    time: float
    killer: str
    victim: str
    assisters: list
    multikill: int = 1      # 連続キル数 (グルーピング後)
    role: str = "kill"     # kill / assist / both

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ScanResult:
    total_events: int
    kills: list
    length: float
    complete: bool
    events: list = field(default_factory=list)  # every normalized match event, for later filtering
    # True when loaded from a saved scan-events.json instead of a fresh
    # 8x scan (replay_flow.load_saved_scan).  Lets the GUI log the reuse
    # honestly instead of claiming a scan just ran.
    reused: bool = False
    # Match time a resumed scan continued from (0.0 = fresh scan).
    # Set when a saved partial scan was picked up after a crash /
    # stop, so the GUI can log that it did not start over.
    resumed_from: float = 0.0
    # Content-duplicate events dropped while collecting / loading
    # (same kill returned again under a different EventID, e.g. after
    # seeking back and replaying).  The GUI logs this so a doubled
    # scan is visible instead of silently inflating the kill count.
    duplicates_removed: int = 0


def _is_finite_number(value) -> bool:
    return isinstance(value, (int, float)) \
        and not isinstance(value, bool) and math.isfinite(value)


def _valid_event_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) \
        and value >= 0


def _valid_name_list(value) -> bool:
    return isinstance(value, list) \
        and all(isinstance(name, str) for name in value)


def _validate_raw_event(e, length: Optional[float] = None) -> bool:
    """Full type check of one raw LiveClientData event.

    Times must be finite numbers (NaN/inf and numeric strings are
    rejected, never coerced), names strings, assisters a string
    list.  ChampionKill events additionally need a non-negative
    integer EventID and non-empty killer/victim.  Anything else is
    dropped by callers instead of crashing or being half-trusted.
    """
    if not isinstance(e, dict):
        return False
    name = e.get("EventName")
    if not isinstance(name, str) or not name:
        return False
    event_time = e.get("EventTime")
    if not _is_finite_number(event_time) or event_time < 0:
        return False
    if length is not None and event_time > length + 1.0:
        return False
    if not _valid_event_id(e.get("EventID")):
        return False
    for field in ("KillerName", "VictimName"):
        if field in e and e[field] is not None \
                and not isinstance(e[field], str):
            return False
    if "Assisters" in e and e["Assisters"] is not None \
            and not _valid_name_list(e["Assisters"]):
        return False
    if name == "ChampionKill":
        if not _valid_event_id(e.get("EventID")):
            return False
        for field in ("KillerName", "VictimName"):
            if not isinstance(e.get(field), str) or not e[field].strip():
                return False
    return True


def _validate_normalized_event(e, length: Optional[float] = None) -> Optional[dict]:
    """Clean copy of a normalized kill dict, or None when invalid."""
    if not isinstance(e, dict):
        return None
    event_id = e.get("event_id")
    event_time = e.get("time")
    killer = e.get("killer")
    victim = e.get("victim")
    assisters = e.get("assisters", [])
    if not _valid_event_id(event_id):
        return None
    if not _is_finite_number(event_time) or event_time < 0:
        return None
    if length is not None and event_time > length + 1.0:
        return None
    if not isinstance(killer, str) or not killer.strip() \
            or not isinstance(victim, str) or not victim.strip():
        return None
    if not _valid_name_list(assisters):
        return None
    return {"event_id": event_id, "time": float(event_time),
            "killer": killer, "victim": victim,
            "assisters": list(assisters)}


def _norm_event(e) -> Optional[dict]:
    """Normalized ChampionKill, or None for other/invalid events."""
    if not isinstance(e, dict) or e.get("EventName") != "ChampionKill":
        return None
    if not _validate_raw_event(e):
        return None
    return {
        "event_id": e["EventID"],
        "time": float(e["EventTime"]),
        "killer": e["KillerName"],
        "victim": e["VictimName"],
        "assisters": list(e.get("Assisters") or []),
    }


# 同一キラーが同一犠牲者をこの秒数以内に再度倒すことはない
# (リスポーン待ちがある) ため、内容が同じキルは重複とみなす。
DUPLICATE_KILL_WINDOW = 1.5


def dedupe_normalized_events(events, window=DUPLICATE_KILL_WINDOW):
    """Drop content-duplicate normalized ChampionKill events.

    The Replay API can return the same kill again under a different
    EventID (seeking back and replaying regenerates events; measured
    2026-12-11: a 33-kill match scanned as 66).  EventID-only dedupe
    misses that, so identity is (killer, victim, time within
    ``window``).  The first copy is kept and assister lists are
    merged.  Returns (deduped_events, removed_count), time-ordered.
    """
    if not _is_finite_number(window) or window < 0:
        raise ValueError(f"dedupe window is not a finite number: {window!r}")
    if not isinstance(events, (list, tuple)):
        raise ValueError("events must be a list of normalized kill dicts")
    # Invalid rows (NaN time, non-string names, ...) are dropped,
    # never coerced: a coerced copy could pass same-match checks
    # with invented content.
    clean = [event for raw in events
             if (event := _validate_normalized_event(raw)) is not None]
    out = []
    last_by_pair = {}
    removed = 0
    for event in sorted(clean, key=lambda e: e["time"]):
        pair = (str(event.get("killer", "")).strip().casefold(),
                str(event.get("victim", "")).strip().casefold())
        prev = last_by_pair.get(pair)
        if prev is not None \
                and abs(float(event["time"]) - float(prev["time"])) <= window:
            for name in event["assisters"]:
                if name not in prev["assisters"]:
                    prev["assisters"].append(name)
            removed += 1
            continue
        out.append(event)
        last_by_pair[pair] = event
    return out, removed


# 既定は8倍速のまま (Aimin要求: 速度を下げず8倍速で安定させる)。
# 対策は速度ではなく、API負荷の削減 (eventdata取得と進捗通知の
# 間引き、不要な書き込みの削減)、開始時の安定待ちと段階的な速度上げ、
# 落ちても続きから集められる途中保存、完了済みスキャンの再利用。
DEFAULT_SCAN_SPEED = 8.0

PARTIAL_SCHEMA = "AC_MONTAGE_SCAN_PARTIAL_V1"


# A partial holds at most a match worth of events; anything bigger
# is corrupt and must not be buffered whole.
MAX_PARTIAL_BYTES = 16 * 1024 * 1024
# Sanity bound for a replay length (4 hours); NaN/inf are rejected
# separately by the finite check.
MAX_MATCH_LENGTH = 4 * 3600.0


def _load_partial(partial_path, length):
    """Saved mid-scan progress, or None.

    Only a partial for the same replay length is resumed.  The whole
    file is validated -- schema, finite length/last_time, and every
    event's types (finite time within the match, integer EventID,
    string names, string assisters, no duplicate EventIDs).  Any
    invalid part discards the partial entirely and the scan starts
    from the beginning (the partial is overwritten as it goes);
    a half-trusted resume could silently skip or invent kills.
    """
    if not partial_path:
        return None
    if not _is_finite_number(length) or not 0 < length <= MAX_MATCH_LENGTH:
        return None
    path = Path(partial_path)
    try:
        if path.stat().st_size > MAX_PARTIAL_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != PARTIAL_SCHEMA:
        return None
    saved_length = data.get("length")
    last_time = data.get("last_time")
    events = data.get("events")
    if not _is_finite_number(saved_length) \
            or abs(float(saved_length) - length) > 0.05:
        return None
    if not _is_finite_number(last_time) \
            or not 0 < float(last_time) < length:
        return None
    if not isinstance(events, list):
        return None
    seen_ids = set()
    for event in events:
        if not _validate_raw_event(event, length=float(length)):
            return None
        if event["EventID"] in seen_ids:
            return None
        seen_ids.add(event["EventID"])
    return float(last_time), events


def _save_partial(partial_path, length, last_time, events):
    """Best-effort atomic save of mid-scan progress."""
    if not partial_path:
        return
    try:
        path = Path(partial_path)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(
            {"schema": PARTIAL_SCHEMA, "length": length,
             "last_time": last_time, "events": events},
            ensure_ascii=False, allow_nan=False), encoding="utf-8")
        tmp.replace(path)
    except (OSError, ValueError, TypeError):
        pass


def _delete_partial(partial_path):
    if not partial_path:
        return
    try:
        Path(partial_path).unlink()
    except OSError:
        pass


def scan_kills(
    api: ReplayAPI,
    player: Optional[Player],
    progress: Optional[Callable] = None,
    stop=None,
    scan_speed: float = DEFAULT_SCAN_SPEED,
    poll: float = 0.5,
    stall_limit: float = 10.0,
    diag_dir: Optional[Path] = None,
    event_mode: str = "kill",  # kill / assist / both
    partial_path=None,
) -> ScanResult:
    """progress(pct, cur_time, length, n_events, n_kills) を随時呼ぶ。"""
    for label, value in (("scan_speed", scan_speed), ("poll", poll),
                         ("stall_limit", stall_limit)):
        if not _is_finite_number(value) or value <= 0:
            raise ReplayApiError(f"{label} が不正です: {value!r}")
    pb = api.playback()
    if not isinstance(pb, dict):
        raise ReplayApiError("リプレイの長さを取得できません。リプレイが再生中か確認してください。")
    raw_length = pb.get("length")
    # NaN/inf/string lengths are rejected outright: NaN comparisons
    # are all False, so a NaN length would slip past `length <= 0`
    # and make every end-of-replay check silently never fire.
    if not _is_finite_number(raw_length) \
            or not 0 < float(raw_length) <= MAX_MATCH_LENGTH:
        raise ReplayApiError("リプレイの長さを取得できません。リプレイが再生中か確認してください。")
    length = float(raw_length)

    # 終端対策: ポーリング1回で進む試合時間は speed*(poll+API遅延) 程度。
    # 8倍速・poll 0.4秒では3秒以上飛ぶため、終端手前1秒の判定では
    # 終端を飛び越えてリプレイが終了し、クライアントごと落ち得る。
    # 残りが slow_zone を切ったら1倍速へ落とし、end_margin を切ったら
    # 到達前に一時停止してから停止状態で終端付近へ seek して回収する。
    slow_zone = max(6.0, scan_speed * (poll + 0.6) + 4.0)
    end_margin = max(1.5, poll + 1.1)
    # 開始直後は2倍速から。終端ゾーン内しかない短いリプレイは1倍速のまま。
    start_speed = min(2.0, scan_speed)
    current_speed = start_speed if length > slow_zone else min(1.0, scan_speed)
    ramp_at = 10.0  # この試合時間を過ぎたら scan_speed へ上げる

    # 読み込み直後は seeking 中のことがある。落ち着くまで待ってから
    # 一時停止・seek(0) する (最大約5秒。終わらなければそのまま進む)。
    settle_deadline = time.time() + 5.0
    while pb.get("seeking") and time.time() < settle_deadline:
        if stop is not None and stop.is_set():
            break
        time.sleep(0.25)
        pb = api.playback()
        if not isinstance(pb, dict):
            raise ReplayApiError("リプレイの再生状態を取得できません。")

    # 途中保存があれば続きから集める (接続切れ・停止で捨てない)。
    # 再開位置の少し前へ戻して境界のイベントを取り直す (EventIDで
    # 重複除去される)。長さが合わない途中保存は無視して最初から。
    partial = _load_partial(partial_path, length)
    resumed_from = partial[0] if partial else 0.0
    seen: dict = {}      # EventID -> raw event
    all_events: list = []
    # Content identity, not only EventID: seeking back and replaying
    # regenerates the same events under new EventIDs (measured
    # 2026-12-11: 33 kills scanned as exactly 66), and a resumed
    # partial meets the regenerated copies at the resume boundary.
    kill_pair_times: dict = {}   # (killer, victim) -> [(time, event)]
    other_content: dict = {}     # (name, time, killer, victim) -> event
    duplicates_removed = 0

    def _content_duplicate(e):
        """The already-collected event this raw event duplicates."""
        if e.get("EventName") == "ChampionKill":
            pair = (str(e.get("KillerName", "")).strip().casefold(),
                    str(e.get("VictimName", "")).strip().casefold())
            t = float(e.get("EventTime", 0.0))
            for prev_t, prev in kill_pair_times.get(pair, []):
                if abs(t - prev_t) <= DUPLICATE_KILL_WINDOW:
                    return prev
            return None
        key = (str(e.get("EventName", "")),
               round(float(e.get("EventTime", 0.0)), 2),
               str(e.get("KillerName", "")).strip().casefold(),
               str(e.get("VictimName", "")).strip().casefold())
        return other_content.get(key)

    def _register(e) -> bool:
        """Add a raw event unless it is already collected.

        Returns True when appended.  Re-polls of the same EventID are
        normal (eventdata returns everything so far) and are not
        counted as duplicates; a content copy under a new EventID is.
        """
        nonlocal duplicates_removed
        if not _validate_raw_event(e, length=length):
            # Invalid event (NaN/string time, non-string name,
            # assisters not a string list, ...): drop it.  Coercing
            # it could invent a kill or crash the whole scan.
            return False
        e = dict(e)
        if e.get("Assisters") is not None:
            e["Assisters"] = list(e["Assisters"])
        key = e["EventID"]
        if key in seen:
            if len(e.get("Assisters", []) or []) \
                    > len(seen[key].get("Assisters", []) or []):
                # Some replay events acquire their full assister list
                # after the first poll.  Refresh without duplicating.
                seen[key].update(e)
            return False
        prev = _content_duplicate(e)
        if prev is not None:
            for name in e.get("Assisters", []) or []:
                if name not in (prev.get("Assisters") or []):
                    prev.setdefault("Assisters", []).append(name)
            # Remember this EventID too, so later polls take the
            # cheap same-ID path instead of re-checking content.
            seen[key] = prev
            duplicates_removed += 1
            return False
        seen[key] = e
        all_events.append(e)
        if e.get("EventName") == "ChampionKill":
            pair = (str(e.get("KillerName", "")).strip().casefold(),
                    str(e.get("VictimName", "")).strip().casefold())
            kill_pair_times.setdefault(pair, []).append(
                (float(e.get("EventTime", 0.0)), e))
        else:
            other_content[(str(e.get("EventName", "")),
                           round(float(e.get("EventTime", 0.0)), 2),
                           str(e.get("KillerName", "")).strip().casefold(),
                           str(e.get("VictimName", "")).strip().casefold())] = e
        return True

    if partial:
        for e in partial[1]:
            _register(e)

    api.set_playback(paused=True)
    api.seek(max(0.0, resumed_from - 2.0) if resumed_from else 0.0)
    api.set_playback(speed=current_speed, paused=False)

    last_t, last_move = -1.0, time.time()
    # 途中保存の再開位置は「最後にイベントを回収した時刻」にする。
    # 再生位置だけ進んで回収していない区間があると、再開時に
    # その区間のイベントを取りこぼすため。
    last_collect_t = resumed_from
    last_collect_wall = 0.0
    saved_count = len(all_events)
    last_save = time.time()
    last_progress_wall = 0.0
    last_progress_pct = -1
    last_stall_write = 0.0
    complete = False

    def collect() -> None:
        events = api.events()
        if not isinstance(events, list):
            raise ReplayApiError("イベント一覧を取得できません。")
        for e in events:
            _register(e)

    mode = event_mode if event_mode in ("kill", "assist", "both") else "kill"

    def _is_target(ne: dict) -> tuple[bool, str]:
        if player is None:  # whole match; role is assigned when filtering afterward
            return True, "kill"
        if is_player_name(ne["killer"], player):
            return True, "kill"
        if any(is_player_name(a, player) for a in ne.get("assisters", [])):
            return True, "assist"
        return False, ""

    def count_kills() -> int:
        n = 0
        for e in all_events:
            ne = _norm_event(e)
            if ne:
                hit, role = _is_target(ne)
                if hit and (mode == "both" or role == mode):
                    n += 1
        return n

    try:
        while True:
            if stop is not None and stop.is_set():
                break
            pb = api.playback()
            raw_t = pb.get("time") if isinstance(pb, dict) else None
            if not _is_finite_number(raw_t) \
                    or not -1.0 <= float(raw_t) <= length + 60.0:
                raise ReplayApiError(
                    "リプレイの再生時刻が不正です。リプレイを再生し直してください。")
            t = max(0.0, float(raw_t))
            # API負荷削減: eventdata は全イベントを返す重い取得なので、
            # 毎ポーリングではなく試合時間10秒ごと (8倍速で約1.25秒
            # ごと) に間引く。従来は0.4秒ごとに playback+eventdata の
            # 2取得 (5回/秒) だったのが、playback 2回/秒+eventdata
            # 約0.8回/秒になる。最終回収は終端で必ず行う。
            if t - last_collect_t >= 10.0 \
                    or time.time() - last_collect_wall >= 2.0:
                collect()
                last_collect_t = max(last_collect_t, t)
                last_collect_wall = time.time()
                if partial_path and len(all_events) != saved_count:
                    # 落ちても続きから集められるよう途中経過を保存。
                    _save_partial(partial_path, length,
                                  last_collect_t, all_events)
                    saved_count = len(all_events)
                    last_save = time.time()
            if progress:
                # 進捗通知も間引く (GUIキューと再描画の負荷削減)。
                pct = min(100.0, 100.0 * t / length)
                if int(pct) != last_progress_pct \
                        or time.time() - last_progress_wall >= 1.0:
                    progress(pct, t, length, len(all_events),
                             count_kills())
                    last_progress_pct = int(pct)
                    last_progress_wall = time.time()
            if length - t <= end_margin:
                # 終端到達前に必ず一時停止する。停止状態で終端付近へ
                # seek し、再生再開せずに最終イベントを回収する。
                complete = True
                api.set_playback(paused=True, speed=1.0)
                current_speed = 1.0
                api.seek(max(0.0, length - 0.5))
                time.sleep(0.3)
                collect()
                last_collect_t = max(last_collect_t, length - 0.5)
                break
            if current_speed < scan_speed and t >= ramp_at \
                    and length - t > slow_zone:
                # 開始直後の低速区間を抜けたら通常のスキャン速度へ。
                current_speed = scan_speed
                api.set_playback(paused=False, speed=current_speed)
            if current_speed > 1.0 and length - t <= slow_zone:
                # ポーリング間隔で終端を飛び越えない速度へ落とす。
                current_speed = 1.0
                api.set_playback(paused=False, speed=current_speed)
            # 停止検知 (同じ画面で止まる問題の対策)
            if t > last_t + 0.05:
                last_t, last_move = t, time.time()
            elif time.time() - last_move > 2.0:
                # 再開の書き込みは2秒に1回まで (不要な書き込み削減)。
                if time.time() - last_stall_write >= 2.0:
                    api.set_playback(paused=False, speed=current_speed)
                    last_stall_write = time.time()
                if time.time() - last_move > stall_limit:
                    raise ReplayApiError("再生が進みません (スキャン中に停止)。LoLが前面で動作しているか確認してください。")
            time.sleep(poll)
    except BaseException:
        # 接続切れ等で落ちても、集めた分は次回の再開用に残す。
        if not complete:
            _save_partial(partial_path, length, last_collect_t, all_events)
        raise
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except ReplayApiError:
            pass
    if complete:
        _delete_partial(partial_path)
    else:
        _save_partial(partial_path, length, last_collect_t, all_events)

    raw_kills = []
    for e in all_events:
        ne = _norm_event(e)
        if ne:
            hit, role = _is_target(ne)
            if hit and (mode == "both" or role == mode):
                raw_kills.append(Kill(ne["event_id"], ne["time"], ne["killer"], ne["victim"], ne["assisters"], role=role))
    raw_kills.sort(key=lambda k: k.time)
    kills = _dedupe_kills(raw_kills)
    _mark_multikills(kills)

    if progress:
        progress(100.0 if complete else 0.0, length, length, len(all_events), len(kills))
    if diag_dir is not None:
        diag_dir.mkdir(parents=True, exist_ok=True)
        (diag_dir / "last_scan_events.json").write_text(
            json.dumps(
                {"player": player.to_dict() if player is not None else None, "length": length, "complete": complete,
                 "total_events": len(all_events), "target_kills": len(kills), "event_mode": mode,
                 "kills": [k.to_dict() for k in kills], "events": all_events},
                ensure_ascii=False, indent=2),
            encoding="utf-8")
    normalized, final_removed = dedupe_normalized_events(
        [ne for e in all_events if (ne := _norm_event(e)) is not None])
    return ScanResult(len(all_events), kills, length, complete,
                      normalized,
                      resumed_from=resumed_from,
                      duplicates_removed=duplicates_removed + final_removed)



def filter_scanned_events(events: list, player: Optional[Player], mode: str = "both") -> list[Kill]:
    """Fast, pure in-memory event filtering. No seeks or Replay API calls.

    An event appears as a kill for its killer and assist for each named assister.
    player=None is a whole-match overview (one record per kill, no double count).
    """
    mode = mode if mode in ("kill", "assist", "both") else "both"
    if not isinstance(events, (list, tuple)):
        raise ValueError("events must be a list")
    out = []
    for raw in events:
        # Both raw (EventName/...) and normalized (event_id/...)
        # rows are fully type-checked; invalid rows are dropped.
        if isinstance(raw, dict) and "EventName" in raw:
            ne = _norm_event(raw)
        else:
            ne = _validate_normalized_event(raw)
        if ne is None:
            continue
        if player is None:
            role = "kill"
        elif is_player_name(ne["killer"], player):
            role = "kill"
        elif any(is_player_name(name, player) for name in ne["assisters"]):
            role = "assist"
        else:
            continue
        if mode != "both" and role != mode:
            continue
        out.append(Kill(ne["event_id"], ne["time"], ne["killer"],
                        ne["victim"], list(ne["assisters"]), role=role))
    out.sort(key=lambda k:k.time)
    out = _dedupe_kills(out)
    _mark_multikills(out)
    return out


def _dedupe_kills(kills: list, same_victim_window: float = 1.5) -> list:
    """Replay API が同じ ChampionKill を別 EventID で重複返却するケースを除去する。

    EventID だけをキーにすると重複を通してしまうため、実際のキル内容
    (killer/victim) と時刻の近さでも判定する。同一キラーが同一犠牲者を
    1.5秒以内に再度倒すことは通常ないので、安全側で最初のイベントを残す。
    """
    out = []
    last_by_pair = {}
    for k in kills:
        killer = k.killer.strip().casefold()
        victim = k.victim.strip().casefold()
        pair = (killer, victim)
        prev = last_by_pair.get(pair)
        if prev is not None and abs(k.time - prev.time) <= same_victim_window:
            continue
        # 時刻だけが同じで EventID だけ違う重複も除去。
        if out and abs(k.time - out[-1].time) <= 0.35 and killer == out[-1].killer.strip().casefold() and victim == out[-1].victim.strip().casefold():
            continue
        out.append(k)
        last_by_pair[pair] = k
    return out


def _mark_multikills(kills: list, window: float = 10.0) -> None:
    """10秒以内の連続キルに multikill 数を付与 (ダブル/トリプル…)。"""
    runs = {}
    for k in kills:
        if k.role != 'kill':
            k.multikill = 1
            continue
        name = k.killer.strip().casefold()
        previous, run = runs.get(name, (None, 0))
        run = run + 1 if previous is not None and k.time - previous <= window else 1
        k.multikill = run
        runs[name] = (k.time, run)


def group_clips(kills: list, pre: float, post: float, merge: bool = True) -> list:
    """キル → クリップ区間 [(start, end, [kills])]。連続キルは1本にまとめる(merge)。"""
    if not _is_finite_number(pre) or pre < 0 \
            or not _is_finite_number(post) or post < 0:
        raise ValueError(f"pre/post must be finite and >= 0: {pre!r}/{post!r}")
    clips: list = []
    for k in kills:
        if not _is_finite_number(getattr(k, "time", None)) or k.time < 0:
            continue
        s, e = max(0.0, k.time - pre), k.time + post
        if merge and clips and s <= clips[-1][1]:
            clips[-1][1] = max(clips[-1][1], e)
            clips[-1][2].append(k)
        else:
            clips.append([s, e, [k]])
    return [(s, e, ks) for s, e, ks in clips]
