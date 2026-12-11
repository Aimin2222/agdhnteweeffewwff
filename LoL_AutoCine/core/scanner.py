# -*- coding: utf-8 -*-
"""全編スキャン: リプレイを倍速で最後まで流し、固定プレイヤーのキルだけを集める。

Replay中の /liveclientdata/eventdata は「現在の再生時刻までのイベント」しか返さない。
そのため手動操作なしで終端まで自動再生しながらイベントを回収し、最後に終端で最終取得する。

終端処理は試験版から意図的に変えている (2026-12-11 実機でクライアントごと
落ちた対策): 試験版は8倍速のまま終端判定し、seek(length-0.5) 後も再生が
続いたまま終端へ到達してリプレイが終了し得た。こちらは終端に近づいたら
1倍速へ落とし、終端到達前に必ず一時停止してから、停止状態で終端付近へ
seek して最終イベントを取得する。再生状態のまま終端へは進まない。
"""
from __future__ import annotations
import json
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


def _norm_event(e: dict) -> Optional[dict]:
    if e.get("EventName") != "ChampionKill":
        return None
    return {
        "event_id": int(e.get("EventID", -1)),
        "time": float(e.get("EventTime", 0.0)),
        "killer": str(e.get("KillerName", "")),
        "victim": str(e.get("VictimName", "")),
        "assisters": list(e.get("Assisters", []) or []),
    }


def scan_kills(
    api: ReplayAPI,
    player: Optional[Player],
    progress: Optional[Callable] = None,
    stop=None,
    scan_speed: float = 8.0,
    poll: float = 0.4,
    stall_limit: float = 10.0,
    diag_dir: Optional[Path] = None,
    event_mode: str = "kill",  # kill / assist / both
) -> ScanResult:
    """progress(pct, cur_time, length, n_events, n_kills) を随時呼ぶ。"""
    pb = api.playback()
    length = float(pb.get("length", 0.0))
    if length <= 0:
        raise ReplayApiError("リプレイの長さを取得できません。リプレイが再生中か確認してください。")

    # 終端対策: ポーリング1回で進む試合時間は speed*(poll+API遅延) 程度。
    # 8倍速・poll 0.4秒では3秒以上飛ぶため、終端手前1秒の判定では
    # 終端を飛び越えてリプレイが終了し、クライアントごと落ち得る。
    # 残りが slow_zone を切ったら1倍速へ落とし、end_margin を切ったら
    # 到達前に一時停止してから停止状態で終端付近へ seek して回収する。
    slow_zone = max(6.0, scan_speed * (poll + 0.6) + 4.0)
    end_margin = max(1.5, poll + 1.1)
    current_speed = scan_speed if length > slow_zone else min(1.0, scan_speed)

    api.set_playback(paused=True)
    api.seek(0.0)
    api.set_playback(speed=current_speed, paused=False)

    seen: dict = {}      # EventID -> raw event
    all_events: list = []
    last_t, last_move = -1.0, time.time()
    complete = False

    def collect() -> None:
        for e in api.events():
            key = int(e.get("EventID", len(all_events)))
            if key not in seen:
                seen[key] = e
                all_events.append(e)
            elif len(e.get("Assisters", []) or []) > len(seen[key].get("Assisters", []) or []):
                # Some replay events acquire their full assister list after
                # the first poll. Refresh an existing event without duplicating it.
                seen[key].update(e)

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
            t = float(pb.get("time", 0.0))
            collect()
            if progress:
                progress(min(100.0, 100.0 * t / length), t, length, len(all_events), count_kills())
            if length - t <= end_margin:
                # 終端到達前に必ず一時停止する。停止状態で終端付近へ
                # seek し、再生再開せずに最終イベントを回収する。
                complete = True
                api.set_playback(paused=True, speed=1.0)
                current_speed = 1.0
                api.seek(max(0.0, length - 0.5))
                time.sleep(0.3)
                collect()
                break
            if current_speed > 1.0 and length - t <= slow_zone:
                # ポーリング間隔で終端を飛び越えない速度へ落とす。
                current_speed = 1.0
                api.set_playback(paused=False, speed=current_speed)
            # 停止検知 (同じ画面で止まる問題の対策)
            if t > last_t + 0.05:
                last_t, last_move = t, time.time()
            elif time.time() - last_move > 2.0:
                api.set_playback(paused=False, speed=current_speed)
                if time.time() - last_move > stall_limit:
                    raise ReplayApiError("再生が進みません (スキャン中に停止)。LoLが前面で動作しているか確認してください。")
            time.sleep(poll)
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except ReplayApiError:
            pass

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
    return ScanResult(len(all_events), kills, length, complete,
                      [ne for e in all_events if (ne := _norm_event(e)) is not None])



def filter_scanned_events(events: list, player: Optional[Player], mode: str = "both") -> list[Kill]:
    """Fast, pure in-memory event filtering. No seeks or Replay API calls.

    An event appears as a kill for its killer and assist for each named assister.
    player=None is a whole-match overview (one record per kill, no double count).
    """
    mode = mode if mode in ("kill", "assist", "both") else "both"
    out = []
    for raw in events:
        ne = _norm_event(raw) if "EventName" in raw else raw
        if ne is None:
            continue
        if player is None:
            role = "kill"
        elif is_player_name(ne.get("killer", ""), player):
            role = "kill"
        elif any(is_player_name(name, player) for name in ne.get("assisters", [])):
            role = "assist"
        else:
            continue
        if mode != "both" and role != mode:
            continue
        out.append(Kill(int(ne.get("event_id", -1)), float(ne.get("time", 0.0)),
                        str(ne.get("killer", "")), str(ne.get("victim", "")),
                        list(ne.get("assisters", []) or []), role=role))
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
    clips: list = []
    for k in kills:
        s, e = max(0.0, k.time - pre), k.time + post
        if merge and clips and s <= clips[-1][1]:
            clips[-1][1] = max(clips[-1][1], e)
            clips[-1][2].append(k)
        else:
            clips.append([s, e, [k]])
    return [(s, e, ks) for s, e, ks in clips]
