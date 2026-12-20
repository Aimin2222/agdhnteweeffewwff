"""リプレイからキル等のイベントを取得する (deepseek-montage standalone)。

実在を確認した取得経路だけを使う:
 1. 再生中 Replay API (https://127.0.0.1:2999):
    - /liveclientdata/eventdata は「現在の再生時刻まで」のイベントしか返さない。
      終端付近ならそのまま使い、途中ならメインアプリと同じ安全な8倍速
      スキャン (一時停止 -> seek(0) -> 8倍速 -> 終端手前で一時停止 ->
      seek(length-0.5) -> 最終回収) で全編を回収する。
    - /replay/playback の length が取れるときは、.rofl 横の保存済み
      スキャンの length と照合してから再利用する (別試合のファイルを
      誤って使わないため)。
 2. dor.gg の matchDetail.json / TotalEvents.json + ClipEvents.json:
    .rofl ファイル名末尾の gameId と一致する試合フォルダがある場合のみ。
    Replay API が使えない場合は、試合長の照合できない保存済みスキャン
    より先に使う (同名ファイルに別試合のスキャンが入っていた実例がある)。
 3. .rofl 横の <stem>.scan-events.json (AC_MONTAGE_EVENT_EXPORT_V1):
    メインアプリが保存した完全スキャン。Replay API が使えない場合のみ
    長さ照合なしで使う (警告を返す)。
 4. .rofl 自体は RIOT ヘッダ + 圧縮バイナリで、標準ライブラリでは
    イベントを読めないため解析経路にしない。

取得できない場合は reason に日本語の理由を入れて返す (無言で空にしない)。
Qt 非依存・追加依存なし。
"""
from __future__ import annotations

import json
import math
import os
import re
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path

REPLAY_API_BASE = "https://127.0.0.1:2999"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_JSON_FILE_BYTES = 16 * 1024 * 1024
MAX_MATCH_LENGTH = 4 * 3600.0
EXPORT_SCHEMA = "AC_MONTAGE_EVENT_EXPORT_V1"
DUPLICATE_KILL_WINDOW = 1.5
DEFAULT_SCAN_SPEED = 8.0

# fix125: skill-cast timing (checked 2026-12-20). No
# SKILL_CAST-like event was observed in any checked source:
# code (montage_studio/*.py + tests/*.py) 0 hits for
# SKILL_CAST/SkillCast/skill_cast/CAST; E:\lol scan caches
# 4 files / 227 events, all normalized kills only with no
# EventName field (_save_scan_file stores kills only, so the
# caches can neither prove nor disprove cast events); dor.gg
# TotalEvents.json 5 non-empty files / 474 events / 15
# distinct EventName values, none cast/ability/level-up;
# logs 2 app logs + 9 montage log/txt, 0 hits. The existing
# "skills" handling (SKILL_LEVEL_UP / ABILITY substrings,
# also unobserved above) is unchanged. So the parser below
# is defensive only: IF a future raw eventdata contains a
# cast-like name it is parsed, but its existence is NOT
# asserted. Until one is observed, callers get the
# kill-minus-1.5s approximation, always labelled
# source="approx_kill_minus_1.5s" so it is never passed
# off as a measured cast time.
SKILL_CAST_APPROX_LEAD_S = 1.5
# A cast older than this before the kill is treated as an
# unrelated earlier trade/poke, not this kill's cast.
# Heuristic, unverified against real cast events (none seen).
SKILL_CAST_EVENT_WINDOW_S = 4.0


class ReplayApiError(Exception):
    """Replay API 通信エラー。connection=True は接続自体が失敗した場合。"""

    def __init__(self, message, connection=False):
        super().__init__(message)
        self.connection = bool(connection)


class ReplayClient:
    """Riot Replay API の最小クライアント (自己署名証明書・プロキシ無効)。"""

    def __init__(self, base=REPLAY_API_BASE, timeout=3.0):
        self.base = str(base or REPLAY_API_BASE).rstrip("/")
        self.timeout = float(timeout)
        ctx = ssl.create_default_context()
        # 順序重要: verify_mode=CERT_NONE の前に check_hostname を切る。
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # Riot のローカル自己署名証明書
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx))

    def _request(self, method, path, body=None, timeout=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            try:
                data = json.dumps(body, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise ReplayApiError(
                    f"{method} {path} -> 送信内容をJSON化できません: {exc}")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(
                    req, timeout=self.timeout if timeout is None
                    else timeout) as resp:
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise ReplayApiError(
                f"{method} {path} -> HTTP {exc.code}") from exc
        except Exception as exc:
            raise ReplayApiError(
                f"{method} {path} -> {exc}", connection=True) from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ReplayApiError(
                f"{method} {path} -> 応答が大きすぎます "
                f"(> {MAX_RESPONSE_BYTES} bytes)", connection=True)
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ReplayApiError(
                f"{method} {path} -> 応答JSONが不正です: {exc}") from exc

    def playback(self):
        r = self._request("GET", "/replay/playback")
        if r is None:
            return {}
        if not isinstance(r, dict):
            raise ReplayApiError("playback 応答が辞書ではありません")
        return r

    def events(self):
        r = self._request("GET", "/liveclientdata/eventdata")
        if r is None:
            return []
        if not isinstance(r, dict):
            raise ReplayApiError("eventdata 応答が辞書ではありません")
        events = r.get("Events")
        if events is None:
            return []
        if not isinstance(events, list):
            raise ReplayApiError("eventdata: Events がリストではありません")
        return events

    def set_playback(self, **kw):
        self._request("POST", "/replay/playback", dict(kw))

    def seek(self, t, wait=6.0):
        t = max(0.0, float(t))
        self.set_playback(time=t)
        deadline = time.time() + float(wait)
        pb = {}
        while time.time() < deadline:
            pb = self.playback()
            if not isinstance(pb, dict) or not pb.get("seeking", False):
                break
            time.sleep(0.05)
        raw = pb.get("time") if isinstance(pb, dict) else None
        return float(raw) if _is_finite_number(raw) else t


def _is_finite_number(value):
    return (isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_raw_event(e, length=None):
    if not isinstance(e, dict):
        return False
    name = e.get("EventName")
    if not isinstance(name, str) or not name:
        return False
    if not _is_finite_number(e.get("EventTime")) \
            or float(e.get("EventTime")) < 0:
        return False
    if length is not None:
        if not _is_finite_number(length) or length <= 0:
            return False
        if float(e.get("EventTime")) > float(length) + 1.0:
            return False
    if not _is_int(e.get("EventID")) or e.get("EventID") < 0:
        return False
    for field in ("KillerName", "VictimName"):
        if field in e and e[field] is not None \
                and not isinstance(e[field], str):
            return False
    if "Assisters" in e and e["Assisters"] is not None:
        if not isinstance(e["Assisters"], list) \
                or not all(isinstance(a, str) for a in e["Assisters"]):
            return False
    if name == "ChampionKill":
        for field in ("KillerName", "VictimName"):
            if not isinstance(e.get(field), str) \
                    or not e[field].strip():
                return False
    return True


def _normalize_raw_events(raw_events, length=None):
    """Riot raw eventdata を重複除去付きのキル/スキル等へ正規化する。"""
    kills = []
    skills = []
    objectives = []
    seen = {}
    kill_times_by_pair = {}
    for raw in raw_events or []:
        if not _valid_raw_event(raw, length):
            continue
        eid = raw["EventID"]
        t = float(raw["EventTime"])
        name = str(raw.get("EventName") or "").upper()
        if eid in seen:
            prev = seen[eid]
            if isinstance(prev, dict):
                new_ass = raw.get("Assisters")
                old_ass = prev.get("assisters")
                if isinstance(new_ass, list) and isinstance(old_ass, list) \
                        and len(new_ass) > len(old_ass):
                    for a in new_ass:
                        if a not in old_ass:
                            old_ass.append(a)
            continue
        if name == "CHAMPIONKILL":
            killer = raw["KillerName"]
            victim = raw["VictimName"]
            assisters = list(raw.get("Assisters") or [])
            pair = (killer.strip().casefold(), victim.strip().casefold())
            dup = None
            for prev_t, prev_k in kill_times_by_pair.get(pair, []):
                if abs(prev_t - t) <= DUPLICATE_KILL_WINDOW:
                    dup = prev_k
                    break
            if dup is not None:
                for a in assisters:
                    if a not in dup["assisters"]:
                        dup["assisters"].append(a)
                seen[eid] = dup
                continue
            kill = {"event_id": eid, "time": t, "killer": killer,
                    "victim": victim, "assisters": assisters,
                    "position": raw.get("position")}
            kills.append(kill)
            seen[eid] = kill
            kill_times_by_pair.setdefault(pair, []).append((t, kill))
        else:
            seen[eid] = True
            if "SKILL_LEVEL_UP" in name or "ABILITY" in name:
                skills.append(t)
            elif ("ELITE_MONSTER" in name or "DRAGON" in name
                  or "BARON" in name):
                objectives.append({"time": t,
                                   "position": raw.get("position")})
    kills.sort(key=lambda k: k["time"])
    skills.sort()
    objectives.sort(key=lambda o: o["time"])
    return {"kills": kills, "skills": skills, "objectives": objectives}


def _is_skill_cast_event_name(name):
    """True only for a cast-like name (CAST + SKILL/ABILITY/
    SPELL). SKILL_LEVEL_UP is deliberately excluded: levelling
    a skill is not casting it, and the old "skills" path
    already handles that name separately."""
    if not isinstance(name, str) or not name:
        return False
    upper = name.upper()
    return "CAST" in upper and any(
        tok in upper for tok in ("SKILL", "ABILITY", "SPELL"))


def parse_skill_cast_events(raw_events, length=None):
    """Parse cast-like rows from raw eventdata / dor
    TotalEvents-shaped dicts. Returns a time-sorted list of
    {"event_id", "time", "event_name", "actor"} dicts,
    deduped by EventID when present. "actor" is KillerName
    when that field is a non-empty string, else None (the
    actor field of a cast event is unobserved, so no other
    field name is guessed). Invalid rows are skipped, in
    line with _normalize_raw_events."""
    if length is not None and (not _is_finite_number(length)
                                or float(length) <= 0):
        return []
    casts = []
    seen = set()
    for raw in raw_events or []:
        if not isinstance(raw, dict):
            continue
        name = raw.get("EventName") or raw.get("type")
        if not _is_skill_cast_event_name(name):
            continue
        t = raw.get("EventTime", raw.get("time"))
        if not _is_finite_number(t) or float(t) < 0:
            continue
        t = float(t)
        if length is not None and t > float(length) + 1.0:
            continue
        eid = raw.get("EventID", raw.get("event_id"))
        if eid is not None and not (_is_int(eid) and eid >= 0):
            continue
        actor = raw.get("KillerName")
        actor = actor.strip() if isinstance(actor, str) \
            and actor.strip() else None
        key = ("id", eid) if eid is not None \
            else ("row", name, t, actor)
        if key in seen:
            continue
        seen.add(key)
        casts.append({"event_id": eid, "time": t,
                      "event_name": name, "actor": actor})
    casts.sort(key=lambda c: c["time"])
    return casts


def approx_skill_cast_time(kill_time,
                           lead_s=SKILL_CAST_APPROX_LEAD_S):
    """kill_time - lead_s, clamped at 0.

    Basis for the default 1.5s: with no cast event available
    (see the fix125 note at SKILL_CAST_APPROX_LEAD_S), the
    cast that produced a kill must precede it by cast
    animation plus projectile travel; 1.5s is the directed
    heuristic covering that span while staying inside the
    pre-kill lead-in. It is NOT measured from real cast
    events (none observed) and must stay labelled as an
    approximation by callers."""
    if not _is_finite_number(kill_time) or float(kill_time) < 0:
        raise ValueError(f"invalid kill_time: {kill_time!r}")
    if not _is_finite_number(lead_s) or float(lead_s) < 0:
        raise ValueError(f"invalid lead_s: {lead_s!r}")
    return max(0.0, float(kill_time) - float(lead_s))


def skill_cast_time_for_kill(kill_time, raw_events=None, *,
                             skill_casts=None, killer_name=None,
                             lead_s=SKILL_CAST_APPROX_LEAD_S,
                             window_s=SKILL_CAST_EVENT_WINDOW_S):
    """Skill-cast time for one kill.

    Returns {"time", "source", "lead_s", "event_name",
    "actor", "event_id"}. source="event" only when a parsed
    cast event lies within [kill_time-window_s, kill_time]
    (latest such cast wins; a cast after the kill cannot
    have caused it; a known actor different from killer_name
    is skipped, an unknown actor is accepted on time alone).
    Otherwise source="approx_kill_minus_<lead>s" and time is
    approx_skill_cast_time(kill_time, lead_s). Pass either
    raw_events (parsed here) or pre-parsed skill_casts."""
    approx = approx_skill_cast_time(kill_time, lead_s)
    if not _is_finite_number(window_s) or float(window_s) < 0:
        raise ValueError(f"invalid window_s: {window_s!r}")
    kill_time = float(kill_time)
    window_s = float(window_s)
    casts = list(skill_casts) if skill_casts is not None \
        else parse_skill_cast_events(raw_events)
    best = None
    for cast in casts:
        if not isinstance(cast, dict):
            continue
        t = cast.get("time")
        if not _is_finite_number(t):
            continue
        t = float(t)
        if t > kill_time or kill_time - t > window_s:
            continue
        actor = cast.get("actor")
        if killer_name and isinstance(actor, str) and actor \
                and actor.strip().casefold() \
                != str(killer_name).strip().casefold():
            continue
        if best is None or t > best["time"]:
            best = {"time": t, "source": "event",
                    "lead_s": kill_time - t,
                    "event_name": cast.get("event_name"),
                    "actor": actor,
                    "event_id": cast.get("event_id")}
    if best is not None:
        return best
    return {"time": approx,
            "source": f"approx_kill_minus_{float(lead_s):g}s",
            "lead_s": kill_time - approx,
            "event_name": None, "actor": None, "event_id": None}


def saved_scan_path(replay_path):
    p = Path(replay_path)
    if p.name.lower().endswith(".scan-events.json"):
        return p
    return p.with_name(p.stem + ".scan-events.json")


def _read_json_capped(path, max_bytes=MAX_JSON_FILE_BYTES):
    try:
        if path.stat().st_size > max_bytes:
            return None, "JSONファイルが大きすぎます"
    except OSError:
        return None, "JSONファイルを読み取れません"
    try:
        return json.loads(path.read_text(encoding="utf-8-sig")), None
    except (OSError, ValueError) as exc:
        return None, f"JSONを読み取れません: {type(exc).__name__}"


def _dedupe_normalized_kills(kill_rows):
    clean = []
    for row in kill_rows:
        if not isinstance(row, dict):
            return None
        event_id = row.get("event_id")
        t = row.get("time")
        killer = row.get("killer")
        victim = row.get("victim")
        assisters = row.get("assisters")
        if not _is_int(event_id) or event_id < 0:
            return None
        if not _is_finite_number(t) or float(t) < 0:
            return None
        if not isinstance(killer, str) or not killer.strip() \
                or not isinstance(victim, str) or not victim.strip():
            return None
        if not isinstance(assisters, list) \
                or not all(isinstance(a, str) for a in assisters):
            return None
        clean.append({"event_id": event_id, "time": float(t),
                      "killer": killer, "victim": victim,
                      "assisters": list(assisters)})
    out = []
    last_by_pair = {}
    for row in sorted(clean, key=lambda x: x["time"]):
        pair = (row["killer"].strip().casefold(),
                row["victim"].strip().casefold())
        prev = last_by_pair.get(pair)
        if prev is not None \
                and abs(row["time"] - prev["time"]) \
                <= DUPLICATE_KILL_WINDOW:
            for a in row["assisters"]:
                if a not in prev["assisters"]:
                    prev["assisters"].append(a)
            continue
        out.append(row)
        last_by_pair[pair] = row
    if len({r["event_id"] for r in out}) != len(out):
        return None
    return out


def _load_saved_scan_file(path, expected_length=None):
    """(data, note) を返す。利用不可なら data=None。note は理由/警告。"""
    path = Path(path)
    if not path.is_file():
        return None, None
    data, err = _read_json_capped(path, MAX_JSON_FILE_BYTES)
    if err:
        return None, f"保存済みスキャンを読めません ({path.name}): {err}"
    if not isinstance(data, dict):
        return None, f"保存済みスキャンが辞書ではありません ({path.name})"
    if data.get("schema") != EXPORT_SCHEMA \
            or data.get("complete") is not True:
        return None, (f"保存済みスキャンが完全な {EXPORT_SCHEMA} "
                      f"ではありません ({path.name})")
    length = data.get("length")
    if not _is_finite_number(length) \
            or not 0 < float(length) <= 7200.0:
        return None, f"保存済みスキャンの試合長が不正です ({path.name})"
    length = float(length)
    if expected_length is not None \
            and abs(length - float(expected_length)) > 0.05:
        return None, (f"保存済みスキャンの試合長({length:.2f}s)が"
                      f"再生中のリプレイ({float(expected_length):.2f}s)と"
                      f"一致しないため使いません ({path.name})")
    raw_events = data.get("events")
    if not isinstance(raw_events, list) or not raw_events:
        return None, f"保存済みスキャンにイベントがありません ({path.name})"
    for row in raw_events:
        if not isinstance(row, dict):
            return None, f"保存済みスキャンのイベント形式が不正です ({path.name})"
        t = row.get("time")
        if not _is_finite_number(t) or float(t) < 0 \
                or float(t) > length + 1.0:
            return None, (f"保存済みスキャンのイベント時刻が不正です "
                          f"({path.name})")
    kills = _dedupe_normalized_kills(raw_events)
    if kills is None or not kills:
        return None, (f"保存済みスキャンのイベント内容が不正です "
                      f"({path.name})")
    return {"kills": kills, "skills": [], "objectives": [],
            "length": length}, None


def _save_scan_file(replay_path, kills, length):
    """fix118: persist a complete scan beside the .rofl.

    The saved-scan reuse path existed but nothing in this app
    ever wrote the file, so every run paid the full 8x scan
    (montage_14 replay_parse=293.08s).  Writing the same
    EXPORT_SCHEMA format _load_saved_scan_file validates makes
    the next run of the same replay skip the scan; length is
    re-checked against the live replay before reuse, so a
    same-name different match is still rejected.  Best-effort:
    a read-only replay folder must not fail collection."""
    try:
        path = saved_scan_path(replay_path)
        if path.name.lower().endswith(".scan-events.json") \
                and Path(replay_path).name.lower().endswith(
                    ".scan-events.json"):
            return None
        events = [{"event_id": k["event_id"], "time": k["time"],
                   "killer": k["killer"], "victim": k["victim"],
                   "assisters": list(k.get("assisters") or [])}
                  for k in kills]
        if not events or _dedupe_normalized_kills(events) is None:
            return None
        payload = {"schema": EXPORT_SCHEMA, "complete": True,
                   "length": float(length), "events": events}
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)
        return path
    except Exception:
        return None


def _playback_length(playback):
    if not isinstance(playback, dict):
        return None
    raw = playback.get("length")
    if not _is_finite_number(raw):
        return None
    value = float(raw)
    if not 0 < value <= MAX_MATCH_LENGTH:
        return None
    return value


def _playback_time(playback):
    if not isinstance(playback, dict):
        return None
    raw = playback.get("time")
    if not _is_finite_number(raw):
        return None
    value = float(raw)
    if not -1.0 <= value <= MAX_MATCH_LENGTH + 60.0:
        return None
    return max(0.0, value)


def _scan_via_api(api, length, progress=None, stop=None,
                  scan_speed=DEFAULT_SCAN_SPEED, poll=0.5,
                  stall_limit=10.0):
    """メインアプリ core/scanner.py の安全な8倍速全編スキャンを移植。

    Returns (raw_events, complete, last_collect_time, error_message).
    接続切れ等で途中終了しても、回収済みイベントは返す。
    """
    if not _is_finite_number(length) \
            or not 0 < float(length) <= MAX_MATCH_LENGTH:
        raise ReplayApiError("リプレイの長さが不正です")
    length = float(length)
    if not _is_finite_number(scan_speed) or scan_speed <= 0 \
            or not _is_finite_number(poll) or poll <= 0:
        raise ReplayApiError("スキャン設定が不正です")
    slow_zone = max(6.0, scan_speed * (poll + 0.6) + 4.0)
    end_margin = max(1.5, poll + 1.1)
    start_speed = min(2.0, scan_speed)
    current_speed = start_speed if length > slow_zone \
        else min(1.0, scan_speed)
    ramp_at = 10.0
    pb = {}
    try:
        pb = api.playback()
    except ReplayApiError as exc:
        return [], False, 0.0, str(exc)
    settle_deadline = time.time() + 5.0
    while isinstance(pb, dict) and pb.get("seeking") \
            and time.time() < settle_deadline:
        if stop is not None and stop.is_set():
            break
        time.sleep(0.25)
        try:
            pb = api.playback()
        except ReplayApiError as exc:
            return [], False, 0.0, str(exc)

    collected = []
    seen_ids = {}

    def collect():
        evs = api.events()
        if not isinstance(evs, list):
            raise ReplayApiError("イベント一覧を取得できません")
        for e in evs:
            if not isinstance(e, dict):
                continue
            eid = e.get("EventID")
            if not _is_int(eid) or eid < 0:
                continue
            if eid not in seen_ids:
                copy = dict(e)
                if isinstance(e.get("Assisters"), list):
                    copy["Assisters"] = list(e.get("Assisters"))
                seen_ids[eid] = copy
                collected.append(copy)
            else:
                old = seen_ids[eid]
                new_ass = e.get("Assisters")
                if isinstance(new_ass, list) \
                        and len(new_ass) > len(old.get("Assisters") or []):
                    old["Assisters"] = list(new_ass)

    last_t = -1.0
    last_move = time.time()
    last_collect_t = 0.0
    last_collect_wall = 0.0
    last_progress_wall = 0.0
    last_progress_pct = -1
    last_stall_write = 0.0
    complete = False
    error = None
    wall_start = time.time()
    wall_limit = max(120.0,
                     length / max(scan_speed, 1.0) * 4.0 + 60.0)
    try:
        api.set_playback(paused=True)
        api.seek(0.0)
        api.set_playback(speed=current_speed, paused=False)
        while True:
            if stop is not None and stop.is_set():
                error = "スキャンを中止しました"
                break
            if time.time() - wall_start > wall_limit:
                raise ReplayApiError(
                    "スキャンが制限時間内に終わりませんでした")
            pb = api.playback()
            t = _playback_time(pb)
            if t is None:
                raise ReplayApiError(
                    "リプレイの再生時刻が不正です。"
                    "リプレイを再生し直してください")
            if t - last_collect_t >= 10.0 \
                    or time.time() - last_collect_wall >= 2.0:
                collect()
                last_collect_t = max(last_collect_t, t)
                last_collect_wall = time.time()
            if progress:
                pct = min(100.0, 100.0 * t / length)
                if int(pct) != last_progress_pct \
                        or time.time() - last_progress_wall >= 1.0:
                    kills_now = len(_normalize_raw_events(
                        collected, length)["kills"])
                    try:
                        progress(pct, t, length, kills_now)
                    except Exception:
                        pass
                    last_progress_pct = int(pct)
                    last_progress_wall = time.time()
            if length - t <= end_margin:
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
                current_speed = scan_speed
                api.set_playback(paused=False, speed=current_speed)
            if current_speed > 1.0 and length - t <= slow_zone:
                current_speed = 1.0
                api.set_playback(paused=False, speed=current_speed)
            if t > last_t + 0.05:
                last_t, last_move = t, time.time()
            elif time.time() - last_move > 2.0:
                if time.time() - last_stall_write >= 2.0:
                    api.set_playback(paused=False,
                                     speed=current_speed)
                    last_stall_write = time.time()
                if time.time() - last_move > stall_limit:
                    raise ReplayApiError(
                        "再生が進みません (スキャン中に停止)。"
                        "LoLが前面で動作しているか確認してください。")
            time.sleep(poll)
    except ReplayApiError as exc:
        error = str(exc)
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except ReplayApiError:
            pass
    return collected, complete, last_collect_t, error


def _same_game_id(raw, game_id):
    if isinstance(raw, bool) or raw is None:
        return False
    if isinstance(raw, int):
        return str(raw) == game_id
    if isinstance(raw, float) and math.isfinite(raw) \
            and raw.is_integer():
        return str(int(raw)) == game_id
    if isinstance(raw, str):
        text = raw.strip()
        return text.isascii() and text.isdigit() \
            and str(int(text)) == game_id
    return False


def game_id_from_replay_path(replay_path):
    try:
        stem = Path(replay_path).stem
    except (TypeError, ValueError):
        return None
    m = re.search(r"(?:^|[-_])(\d{4,})$", stem)
    return m.group(1) if m else None


def _dor_roots(replay_path=None):
    roots = []
    seen = set()

    def add(path):
        if not path:
            return
        try:
            p = Path(path)
            key = str(p).lower()
        except (TypeError, ValueError, OSError):
            return
        if key not in seen:
            seen.add(key)
            roots.append(p)

    env = os.environ.get("MONTAGE_DOR_DIR")
    if env:
        for part in env.split(os.pathsep):
            for piece in part.split(";"):
                if piece.strip():
                    add(piece.strip())
    if replay_path:
        try:
            parent = Path(replay_path).resolve().parent
            add(parent / "DOR")
        except (OSError, ValueError):
            pass
    for base in (r"E:\lol\DOR", r"D:\lol\DOR", r"C:\lol\DOR",
                 r"E:\DOR", r"D:\DOR"):
        add(base)
    return roots


def _dor_name_map(match_detail):
    id_map = {}
    identities = match_detail.get("participantIdentities")
    if not isinstance(identities, list):
        return id_map
    for entry in identities:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("participantId")
        if not _is_int(pid):
            continue
        player = entry.get("player")
        if not isinstance(player, dict):
            player = {}
        name = player.get("summonerName")
        if not isinstance(name, str) or not name.strip():
            name = player.get("gameName")
        if not isinstance(name, str) or not name.strip():
            name = f"Player {pid}"
        id_map[pid] = name
    return id_map


def _parse_dor_match_detail(data, game_id):
    if not isinstance(data, dict):
        return None
    md = data.get("matchDetail")
    if not isinstance(md, dict):
        return None
    raw_id = md.get("gameId")
    if raw_id is None:
        raw_id = md.get("matchId")
    if not _same_game_id(raw_id, game_id):
        return None
    timeline = data.get("matchTimeline")
    frames = timeline.get("frames") if isinstance(timeline, dict) else None
    if not isinstance(frames, list):
        return None
    duration = md.get("gameDuration")
    if not _is_finite_number(duration) or float(duration) <= 0:
        max_ts = 0.0
        for fr in frames:
            if isinstance(fr, dict) and _is_finite_number(
                    fr.get("timestamp")):
                max_ts = max(max_ts, float(fr["timestamp"]))
        duration = max_ts / 1000.0
    if not _is_finite_number(duration) \
            or not 0 < float(duration) <= MAX_MATCH_LENGTH:
        return None
    duration = float(duration)
    id_map = _dor_name_map(md)
    kills = []
    objectives = []
    next_id = 1
    for fr in frames:
        if not isinstance(fr, dict):
            continue
        evs = fr.get("events")
        if not isinstance(evs, list):
            continue
        for ev in evs:
            if not isinstance(ev, dict):
                continue
            kind = ev.get("type")
            ts = ev.get("timestamp")
            if not _is_finite_number(ts) or float(ts) < 0:
                continue
            t = float(ts) / 1000.0  # match-v5 timeline はミリ秒 (実ファイル確認済み)
            if t > duration + 60.0:
                continue
            pos = ev.get("position")
            if isinstance(pos, dict):
                x, y = pos.get("x"), pos.get("y")
                if not (_is_finite_number(x) and _is_finite_number(y)):
                    pos = None
                else:
                    pos = {"x": x, "y": y}
            else:
                pos = None
            if kind == "CHAMPION_KILL":
                killer_id = ev.get("killerId")
                victim_id = ev.get("victimId")
                if not _is_int(killer_id) or not _is_int(victim_id):
                    continue
                victim = id_map.get(victim_id)
                if not isinstance(victim, str) or not victim.strip():
                    continue
                if killer_id == 0:
                    killer = "Turret"
                else:
                    killer = id_map.get(killer_id)
                    if not isinstance(killer, str) or not killer.strip():
                        continue
                assisters = []
                raw_ass = ev.get("assistingParticipantIds")
                if isinstance(raw_ass, list):
                    for aid in raw_ass:
                        if _is_int(aid) and aid in id_map:
                            name = id_map[aid]
                            if name not in assisters:
                                assisters.append(name)
                kills.append({
                    "event_id": next_id, "time": t,
                    "killer": killer, "victim": victim,
                    "assisters": assisters, "position": pos})
                next_id += 1
            elif kind == "ELITE_MONSTER_KILL":
                objectives.append({"time": t, "position": pos})
    if not kills:
        return None
    kills.sort(key=lambda k: k["time"])
    objectives.sort(key=lambda o: o["time"])
    return {"kills": kills, "skills": [], "objectives": objectives,
            "length": duration, "source": "dor_json_matchdetail"}


def _parse_dor_total_events(total, clip, game_id):
    if not isinstance(clip, dict):
        return None
    basic = clip.get("basicGameData")
    if not isinstance(basic, dict):
        return None
    raw_id = basic.get("matchId")
    if raw_id is None:
        raw_id = basic.get("gameId")
    if not _same_game_id(raw_id, game_id):
        return None
    if not isinstance(total, dict):
        return None
    raw_events = total.get("totalEvents")
    if not isinstance(raw_events, list) or not raw_events:
        return None
    kills = []
    skills = []
    objectives = []
    seen_ids = set()
    for raw in raw_events:
        if not isinstance(raw, dict):
            continue
        eid = raw.get("EventID")
        t = raw.get("EventTime")
        name = raw.get("EventName")
        if not _is_int(eid) or eid < 0 or eid in seen_ids:
            continue
        if not _is_finite_number(t) or float(t) < 0 \
                or not isinstance(name, str) or not name:
            continue
        t = float(t)
        if t > MAX_MATCH_LENGTH + 60.0:
            continue
        seen_ids.add(eid)
        if name == "ChampionKill":
            killer = raw.get("KillerName")
            victim = raw.get("VictimName")
            assisters = raw.get("Assisters")
            if not isinstance(killer, str) or not killer.strip() \
                    or not isinstance(victim, str) or not victim.strip():
                continue
            if assisters is None:
                assisters = []
            if not isinstance(assisters, list) \
                    or not all(isinstance(a, str) for a in assisters):
                continue
            kills.append({"event_id": eid, "time": t,
                          "killer": killer, "victim": victim,
                          "assisters": list(assisters),
                          "position": None})
        elif "SKILL_LEVEL_UP" in name.upper() \
                or "ABILITY" in name.upper():
            skills.append(t)
        elif "ELITE_MONSTER" in name.upper():
            objectives.append({"time": t, "position": None})
    if not kills:
        return None
    kills = _dedupe_normalized_kills(kills)
    if not kills:
        return None
    kills.sort(key=lambda k: k["time"])
    duration = basic.get("gameDuration")
    length = float(duration) if _is_finite_number(duration) \
        and float(duration) > 0 else None
    return {"kills": kills, "skills": sorted(skills),
            "objectives": sorted(objectives, key=lambda o: o["time"]),
            "length": length, "source": "dor_json_total_events"}


def _load_dor_match(replay_path, dor_roots=None, game_id=None):
    """(data, note) を返す。ファイル名末尾の gameId と一致する試合だけ使う。"""
    gid = game_id or game_id_from_replay_path(replay_path)
    if not gid:
        return None, "ファイル名から試合IDを特定できないため dor.gg JSON は使いません"
    roots = dor_roots if dor_roots is not None else _dor_roots(replay_path)
    saw_any_root = False
    for root in roots:
        try:
            if not Path(root).is_dir():
                continue
        except (OSError, ValueError):
            continue
        saw_any_root = True
        try:
            dirs = [d for d in Path(root).iterdir() if d.is_dir()]
            dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for folder in dirs[:200]:
            md_path = folder / "matchDetail.json"
            if md_path.is_file():
                data, err = _read_json_capped(md_path, 8 * 1024 * 1024)
                if data is not None:
                    parsed = _parse_dor_match_detail(data, gid)
                    if parsed is not None:
                        return parsed, None
            clip_path = folder / "ClipEvents.json"
            total_path = folder / "TotalEvents.json"
            if clip_path.is_file() and total_path.is_file():
                clip, _ = _read_json_capped(clip_path, 2 * 1024 * 1024)
                basic = clip.get("basicGameData") if isinstance(
                    clip, dict) else None
                raw_id = basic.get("matchId") if isinstance(
                    basic, dict) else None
                if not _same_game_id(raw_id, gid):
                    continue
                total, _ = _read_json_capped(total_path, 2 * 1024 * 1024)
                parsed = _parse_dor_total_events(total, clip, gid)
                if parsed is not None:
                    return parsed, None
        # 見つからなくても他rootを確認
    if not saw_any_root:
        return None, "dor.gg のフォルダ (DOR) が見つかりません"
    return None, (f"gameId {gid} と一致する dor.gg の試合 JSON が"
                  f"見つかりません")


def enrich_kill_positions(kills, replay_path=None, dor_roots=None,
                          warnings=None):
    """fix95: fill missing kill positions from DOR matchDetail timeline.

    Replay-API scan events (Live Client eventdata) carry no position,
    so 3D filming had no target and filmed wherever the camera was.
    matchDetail.json timeline CHAMPION_KILL events carry {"x","y"}.
    A file is used only when >=60% (and >=3) of the kills match a
    timeline kill within 1.5s, so a different match cannot leak in
    (gameId spaces differ between .rofl name and matchDetail, verified
    on the real folder 2026-12-16, so time matching is the guard).
    Returns number of positions filled.
    """
    if not kills or all(isinstance(k.get("position"), dict)
                         for k in kills if isinstance(k, dict)):
        return 0
    roots = dor_roots if dor_roots is not None else _dor_roots(replay_path)
    best = None  # (matched_count, [(kill, pos), ...])
    for root in roots:
        try:
            if not Path(root).is_dir():
                continue
            dirs = [d for d in Path(root).iterdir() if d.is_dir()]
            dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for folder in dirs[:200]:
            md_path = folder / "matchDetail.json"
            if not md_path.is_file():
                continue
            data, _err = _read_json_capped(md_path, 8 * 1024 * 1024)
            if not isinstance(data, dict):
                continue
            timeline = data.get("matchTimeline")
            frames = timeline.get("frames") if isinstance(
                timeline, dict) else None
            if not isinstance(frames, list):
                continue
            tl = []
            for fr in frames:
                if not isinstance(fr, dict):
                    continue
                for ev in fr.get("events") or []:
                    if not isinstance(ev, dict):
                        continue
                    if ev.get("type") != "CHAMPION_KILL":
                        continue
                    ts, pos = ev.get("timestamp"), ev.get("position")
                    if not _is_finite_number(ts) or not isinstance(pos, dict):
                        continue
                    x, y = pos.get("x"), pos.get("y")
                    if _is_finite_number(x) and _is_finite_number(y):
                        tl.append((float(ts) / 1000.0,
                                   {"x": float(x), "y": float(y)}))
            if not tl:
                continue
            pairs = []
            for k in kills:
                if not isinstance(k, dict) or isinstance(
                        k.get("position"), dict):
                    continue
                t = k.get("time")
                if not _is_finite_number(t):
                    continue
                near = min(tl, key=lambda p: abs(p[0] - float(t)))
                if abs(near[0] - float(t)) <= 1.5:
                    pairs.append((k, near[1]))
            if best is None or len(pairs) > best[0]:
                best = (len(pairs), pairs)
    need = max(3, int(len(kills) * 0.6))
    if not best or best[0] < need:
        if warnings is not None:
            warnings.append(
                "キル位置を補完できる dor.gg matchDetail.json が"
                "見つかりません（3D撮影の対象位置なし）")
        return 0
    for k, pos in best[1]:
        k["position"] = pos
    if warnings is not None:
        warnings.append(
            f"キル位置を dor.gg matchDetail.json から補完: "
            f"{best[0]}/{len(kills)}件")
    return best[0]


def _result(source, *, kills, skills, objectives, length, complete,
            warnings, attempts, reason=None):
    return {
        "source": source,
        "reason": reason,
        "warnings": list(warnings),
        "attempts": list(attempts),
        "length": length,
        "complete": bool(complete),
        "kills": list(kills),
        "skills": list(skills),
        "objectives": list(objectives),
    }


def _collect_replay_events_impl(replay_path, *, api=None, progress=None, log=None,
                          stop=None, allow_scan=True, scan_speed=None,
                          dor_roots=None):
    """リプレイからキル等を取得する。戻り値は _result と同じ dict。"""
    warnings = []
    attempts = []
    base = {"kills": [], "skills": [], "objectives": []}

    def emit_log(message):
        if callable(log):
            try:
                log(message)
            except Exception:
                pass

    if not replay_path:
        return _result(
            None, **base, length=None, complete=False, warnings=[],
            attempts=[],
            reason="リプレイファイルが指定されていません")

    try:
        path = Path(replay_path)
    except (TypeError, ValueError):
        return _result(
            None, **base, length=None, complete=False, warnings=[],
            attempts=[],
            reason=f"リプレイパスの形式が不正です: {replay_path!r}")

    # 保存済みスキャンJSONが直接渡された場合
    if path.name.lower().endswith(".scan-events.json"):
        attempts.append("saved_scan")
        data, note = _load_saved_scan_file(path, None)
        if data is not None:
            return _result(
                "saved_scan", kills=data["kills"], skills=[],
                objectives=[], length=data["length"], complete=True,
                warnings=warnings, attempts=attempts)
        return _result(
            None, **base, length=None, complete=False,
            warnings=warnings, attempts=attempts,
            reason=note or "保存済みスキャンを利用できません")

    if not path.is_file():
        warnings.append(f"リプレイファイルが見つかりません: {path}")

    client = api if api is not None else ReplayClient()
    playback = None
    playback_error = None
    live_length = None
    attempts.append("replay_api")
    try:
        playback = client.playback()
        live_length = _playback_length(playback)
        if live_length is None:
            playback_error = ("リプレイAPIの応答に有効な試合長"
                              "(length)がありません")
    except ReplayApiError as exc:
        playback_error = str(exc)
        playback = None

    # 1) 再生中 Replay API
    if live_length is not None:
        saved, note = _load_saved_scan_file(
            saved_scan_path(path), expected_length=live_length)
        if note:
            warnings.append(note)
        if saved is not None:
            attempts.append("saved_scan")
            warnings.append(
                f"保存済みスキャンを再利用しました ({len(saved['kills'])}件)")
            return _result(
                "saved_scan", kills=saved["kills"], skills=[],
                objectives=[], length=saved["length"], complete=True,
                warnings=warnings, attempts=attempts)

        live_raw = None
        live_parsed = None
        try:
            live_raw = client.events()
            live_parsed = _normalize_raw_events(live_raw, live_length)
        except ReplayApiError as exc:
            warnings.append(f"Replay API のイベント取得に失敗: {exc}")

        playback_time = _playback_time(playback)
        if live_parsed is not None and playback_time is not None \
                and live_length - playback_time <= 2.0 \
                and isinstance(live_raw, list) and live_raw:
            attempts.append("replay_api_end")
            _save_scan_file(path, live_parsed["kills"],
                            live_length)
            reason = None
            if not live_parsed["kills"]:
                reason = ("この試合に ChampionKill イベントは"
                          "ありませんでした (再生終端のイベント取得)")
            return _result(
                "replay_api_end", kills=live_parsed["kills"],
                skills=live_parsed["skills"],
                objectives=live_parsed["objectives"],
                length=live_length, complete=True,
                warnings=warnings, attempts=attempts, reason=reason)

        if allow_scan:
            emit_log("リプレイが終端付近ではないため、全編スキャンで"
                     "イベントを回収します (8倍速)")
            attempts.append("replay_api_scan")
            speed = (scan_speed if _is_finite_number(scan_speed)
                     and scan_speed > 0 else DEFAULT_SCAN_SPEED)
            try:
                raw_all, complete, last_t, scan_err = _scan_via_api(
                    client, live_length, progress=progress, stop=stop,
                    scan_speed=speed)
            except ReplayApiError as exc:
                raw_all, complete, last_t, scan_err = [], False, 0.0, str(exc)
            except Exception as exc:
                raw_all, complete, last_t, scan_err = (
                    [], False, 0.0, f"{type(exc).__name__}: {exc}")
            if scan_err:
                warnings.append(f"リプレイスキャンが途中で止まりました: "
                                f"{scan_err}")
            parsed_scan = _normalize_raw_events(raw_all, live_length)
            if parsed_scan["kills"] or (complete and not scan_err
                                        and raw_all):
                interrupted = bool(scan_err) or not complete
                source = ("replay_api_partial" if interrupted
                          else "replay_api_scan")
                reason = None
                if interrupted:
                    reason = (f"リプレイのスキャンが試合時間 "
                              f"{last_t:.0f}/{live_length:.0f}s で"
                              f"止まったため、そこまでの"
                              f"{len(parsed_scan['kills'])}件だけ取得しました"
                              f" ({scan_err or '停止'})")
                elif not parsed_scan["kills"]:
                    reason = ("この試合に ChampionKill イベントは"
                              "ありませんでした (全編スキャン完了)")
                if not interrupted:
                    _saved = _save_scan_file(
                        path, parsed_scan["kills"], live_length)
                    if _saved is not None:
                        warnings.append(
                            f"スキャン結果を保存しました ({_saved.name})"
                            "。次回は全編スキャンを省略します")
                return _result(
                    source, kills=parsed_scan["kills"],
                    skills=parsed_scan["skills"],
                    objectives=parsed_scan["objectives"],
                    length=live_length, complete=not interrupted,
                    warnings=warnings, attempts=attempts, reason=reason)
            # スキャンでキルが取れなかった場合、途中の live eventdata に
            # キルがあれば部分取得として返す。
            if live_parsed is not None and live_parsed["kills"]:
                reason = (f"リプレイの全編スキャンを完了できなかったため、"
                          f"現在の再生位置までの"
                          f"{len(live_parsed['kills'])}件だけ取得しました")
                if scan_err:
                    reason += f" ({scan_err})"
                return _result(
                    "replay_api_partial", kills=live_parsed["kills"],
                    skills=live_parsed["skills"],
                    objectives=live_parsed["objectives"],
                    length=live_length, complete=False,
                    warnings=warnings, attempts=attempts, reason=reason)
        else:
            if live_parsed is not None and live_parsed["kills"]:
                src = ("replay_api_current"
                       if playback_time is None
                       else f"replay_api_current@{playback_time:.0f}s")
                attempts.append("replay_api_current")
                reason = (f"リプレイが途中の状態でスキャンしなかったため、"
                          f"現在の再生位置までの"
                          f"{len(live_parsed['kills'])}件だけ取得しました")
                return _result(
                    "replay_api_current", kills=live_parsed["kills"],
                    skills=live_parsed["skills"],
                    objectives=live_parsed["objectives"],
                    length=live_length, complete=False,
                    warnings=warnings, attempts=attempts, reason=reason)

    # 2) dor.gg JSON (ファイル名末尾の gameId と一致する試合のみ)。
    #    試合長の照合ができない保存済みスキャンより先に使う
    #    (同名ファイルに別試合のスキャンが入っていた実例があるため)。
    attempts.append("dor_json")
    dor, dor_note = _load_dor_match(path, dor_roots=dor_roots)
    if dor is not None:
        attempts.append(dor["source"])
        return _result(
            dor["source"], kills=dor["kills"], skills=dor["skills"],
            objectives=dor["objectives"], length=dor.get("length"),
            complete=True, warnings=warnings, attempts=attempts)
    if dor_note:
        warnings.append(dor_note)

    # 3) 保存済みスキャン (Replay APIが使えない場合のみ、長さ照合なし)
    if live_length is None:
        saved, note = _load_saved_scan_file(saved_scan_path(path), None)
        if note:
            warnings.append(note)
        if saved is not None:
            attempts.append("saved_scan")
            warnings.append(
                "Replay APIに接続できないため、保存済みスキャンを"
                "試合長の照合なしで使用しました")
            return _result(
                "saved_scan", kills=saved["kills"], skills=[],
                objectives=[], length=saved["length"], complete=True,
                warnings=warnings, attempts=attempts)

    # 4) 取得できなかった理由を具体的に返す
    parts = []
    if playback_error:
        parts.append(
            f"リプレイAPI ({REPLAY_API_BASE}) に接続できませんでした "
            f"({playback_error})")
    elif live_length is None:
        parts.append("リプレイAPIから試合長を取得できませんでした")
    else:
        parts.append("再生中のリプレイからキルイベントを取得できませんでした")
    if not path.is_file():
        parts.append(f"リプレイファイルが見つかりません: {path}")
    for w in warnings:
        if "保存済みスキャン" in w or "一致しない" in w:
            parts.append(w)
            break
    parts.append(
        "LoLクライアントでリプレイを再生中に生成するか、"
        "メインアプリでスキャンして .rofl の横に "
        f"{path.stem}.scan-events.json を保存してください")
    return _result(
        None, **base, length=live_length, complete=False,
        warnings=warnings, attempts=attempts,
        reason="。".join(parts))


def collect_replay_events(replay_path, *, api=None, progress=None, log=None,
                          stop=None, allow_scan=True, scan_speed=None,
                          dor_roots=None):
    """fix108: enrich kill positions ONCE for every collection path.

    Previously only saved_scan / replay_api_end / replay_api_scan
    called enrich_kill_positions; partial-live, allow_scan=False and
    DOR TotalEvents paths never got positions.  The wrapper runs it
    once on whatever kills were collected (no-op when all already
    have positions or no matching dor.gg folder exists)."""
    result = _collect_replay_events_impl(
        replay_path, api=api, progress=progress, log=log, stop=stop,
        allow_scan=allow_scan, scan_speed=scan_speed,
        dor_roots=dor_roots)
    kills = result.get("kills") if isinstance(result, dict) else None
    if kills:
        warnings = result.setdefault("warnings", [])
        try:
            enrich_kill_positions(kills, replay_path, dor_roots, warnings)
        except Exception as exc:
            warnings.append(f"キル位置補完に失敗: {exc}")
    return result
