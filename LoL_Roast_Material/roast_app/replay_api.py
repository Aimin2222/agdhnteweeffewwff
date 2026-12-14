# -*- coding: utf-8 -*-
"""Own LoL replay / live-client API client for the roast app.

Independent implementation (Aimin 2026-12-14): this app does not
import or reference the montage app.  It talks directly to the
local endpoints the LoL client exposes while a replay is open:

* ``GET/POST /replay/playback``   pause / speed / seek / length
* ``GET/POST /replay/render``     camera mode / attach / HUD
* ``GET/POST /replay/recording``  game-side recording
* ``GET /liveclientdata/playerlist``  the 10 players
* ``GET /liveclientdata/eventdata``   match events (kill feed)

The client serves these on https://127.0.0.1:2999 with a
self-signed certificate, so verification is off for this
loopback-only connection.
"""
from __future__ import annotations

import json
import re
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

BASE_URL = "https://127.0.0.1:2999"


class ReplayApiError(RuntimeError):
    """The local replay API could not be reached or answered badly."""


def _norm(name):
    return re.sub(r"\s+", "", str(name or "")).casefold()


def split_riot_id(value):
    """(game name, tag) from 'name#TAG' (tag may be '')."""
    text = str(value or "").strip()
    if "#" in text:
        game, _, tag = text.partition("#")
        return game.strip(), tag.strip()
    return text, ""


@dataclass
class Player:
    """One player in the open replay (own shape, no montage types)."""
    name: str = ""              # summoner name as reported (may
                                # carry a #TAG suffix)
    riot_id: str = ""
    champion: str = ""          # display champion name
    champion_raw: str = ""      # e.g. Aphelios (file naming)
    team: str = ""              # ORDER / CHAOS as reported
    selection_name: str = ""    # name the camera attaches by
    game_name: str = ""         # name without the #TAG part
    tag: str = ""               # Riot ID tag line ('' if none)

    def aliases(self):
        out = set()
        for value in (self.name, self.riot_id, self.champion,
                      self.champion_raw, self.selection_name,
                      self.game_name):
            if value:
                out.add(_norm(value))
                if "#" in str(value):
                    out.add(_norm(str(value).split("#")[0]))
        return out

    def label(self):
        team = {"ORDER": "BLUE", "CHAOS": "RED"}.get(
            str(self.team).upper(), self.team or "?")
        return f"[{team}] {self.champion}  -  {self.name}"


@dataclass
class ScanResult:
    events: list = field(default_factory=list)
    length: float = 0.0
    complete: bool = False
    total_events: int = 0
    # Time-series samples taken during the scan (items / scores /
    # level / active-player gold), so commentary does not need a
    # permanent scoreboard overlay.  See timeline_sample_from().
    timeline: list = field(default_factory=list)
    timeline_errors: list = field(default_factory=list)


class ReplayAPI:
    """Minimal loopback client for the replay endpoints."""

    def __init__(self, base_url=BASE_URL, timeout=10.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._ctx = ssl._create_unverified_context()
        self._opener = urllib.request.build_opener(
            urllib.request.HTTPSHandler(context=self._ctx),
            # Loopback must never go through a proxy.
            urllib.request.ProxyHandler({}))

    def close(self):
        pass

    def get(self, path):
        return self._request("GET", path)

    def post(self, path, payload):
        return self._request("POST", path, payload)

    def _request(self, method, path, payload=None):
        url = self.base_url + path
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                body = resp.read()
        except (urllib.error.URLError, OSError) as exc:
            raise ReplayApiError(
                f"リプレイAPIに接続できません（{method} {path}）: {exc}"
            ) from exc
        if not body:
            return {}
        try:
            return json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # -- playback ----------------------------------------------------
    def playback(self):
        state = self.get("/replay/playback")
        if not isinstance(state, dict):
            raise ReplayApiError("再生状態を読み取れませんでした")
        return state

    def set_playback(self, **fields):
        return self.post("/replay/playback", fields)

    # -- render / camera ----------------------------------------------
    def render(self):
        state = self.get("/replay/render")
        return state if isinstance(state, dict) else {}

    def set_render(self, **fields):
        return self.post("/replay/render", fields)

    # -- recording ------------------------------------------------------
    def recording_state(self):
        state = self.get("/replay/recording")
        return state if isinstance(state, dict) else {}

    def set_recording(self, payload):
        return self.post("/replay/recording", payload)

    # -- live client data ----------------------------------------------
    def playerlist(self):
        data = self.get("/liveclientdata/playerlist")
        return data if isinstance(data, list) else []

    def activeplayer(self):
        data = self.get("/liveclientdata/activeplayer")
        return data if isinstance(data, dict) else {}

    def gamestats(self):
        data = self.get("/liveclientdata/gamestats")
        return data if isinstance(data, dict) else {}

    def eventdata(self):
        data = self.get("/liveclientdata/eventdata")
        if isinstance(data, dict):
            events = data.get("Events")
            return events if isinstance(events, list) else []
        return data if isinstance(data, list) else []


def detect_open_replay(api=None):
    """Is a replay open in the client right now?

    Returns {"running": bool, "length": seconds}.  The open replay
    itself is the source; no .rofl file identification is needed.
    """
    own = api is None
    api = api or ReplayAPI(timeout=3.0)
    try:
        state = api.playback()
        length = float(state.get("length") or 0)
        return {"running": length > 0, "length": length,
                "time": float(state.get("time") or 0)}
    except Exception:
        return {"running": False, "length": 0.0, "time": 0.0}
    finally:
        if own:
            api.close()


def _champion_raw(row):
    raw = str(row.get("rawChampionName") or "")
    # "game_character_displayname_Aphelios" -> "Aphelios"
    if "_" in raw:
        raw = raw.rsplit("_", 1)[-1]
    return raw


def fetch_players(api, stop=None):
    """The 10 players of the open replay, own Player objects."""
    rows = api.playerlist()
    players = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("summonerName") or "")
        if not name:
            continue
        champion = str(row.get("championName") or "")
        # summonerName may carry a #TAG suffix ('ゆーとく#omti');
        # the camera's selectionName rejects the tagged form
        # (readback came back empty on the PC, 2026-12-14), so keep
        # game name and tag separate and attach by the game name.
        game_name, tag = split_riot_id(name)
        riot_game = str(row.get("riotIdGameName") or "")
        riot_tag = str(row.get("riotIdTagLine") or "")
        if riot_game:
            game_name = split_riot_id(riot_game)[0] or game_name
        if riot_tag:
            tag = riot_tag.lstrip("#")
        riot_id = str(row.get("riotId") or "")
        if not riot_id and game_name and tag:
            riot_id = f"{game_name}#{tag}"
        players.append(Player(
            name=name,
            riot_id=riot_id,
            champion=champion or _champion_raw(row),
            champion_raw=_champion_raw(row),
            team=str(row.get("team") or ""),
            selection_name=game_name or name,
            game_name=game_name,
            tag=tag,
        ))
    if not players:
        raise ReplayApiError(
            "プレイヤー一覧を取得できませんでした。"
            "リプレイが開いているか確認してください")
    warning = ""
    if len(players) != 10:
        warning = f"プレイヤーが{len(players)}人しか取得できませんでした"
    return players, warning


def _event_signature(event):
    """Identity of one event ignoring EventID *and* EventTime.

    The event feed is cumulative for the replay session: seeking
    back and replaying re-fires past events under new EventIDs,
    and the re-fired copies carry slightly shifted EventTimes
    (PC log 2026-12-14: the same kill at 27:23 and 27:24, four
    copies in all, 24/21/44 instead of 6/5/11).  Exact-content
    keys therefore miss them.  Participants + event name are
    the identity; the time is matched with a tolerance window
    in dedupe_events().
    """
    body = {k: v for k, v in event.items()
            if k not in ("EventID", "EventTime", "Assisters")}
    return json.dumps(body, ensure_ascii=False, sort_keys=True,
                      default=str)


# Re-fired copies land within about a second of the original;
# the same killer cannot kill the same victim again inside this
# window (respawn alone takes longer), so merging is safe.
DEDUPE_WINDOW_SECONDS = 2.5


def dedupe_events(events, window=DEDUPE_WINDOW_SECONDS):
    """Collapse re-fired copies of the same event into one.

    Same signature (name + participants) within ``window``
    seconds is one event: keep the earliest time and union the
    assisters.  Genuinely repeated events further apart (the
    same pair fighting again a minute later) stay separate.
    """
    rows = []
    for event in events or []:
        if not isinstance(event, dict):
            continue
        try:
            t = float(event.get("EventTime") or 0)
        except (TypeError, ValueError):
            continue
        rows.append((t, event))
    rows.sort(key=lambda item: item[0])
    kept = []          # list of [time, event-dict-copy]
    for t, event in rows:
        signature = _event_signature(event)
        match = None
        for entry in reversed(kept):
            if t - entry[0] > window:
                break
            if _event_signature(entry[1]) == signature:
                match = entry
                break
        if match is None:
            kept.append([t, dict(event)])
        else:
            assisters = list(match[1].get("Assisters") or [])
            for name in event.get("Assisters") or []:
                if name not in assisters:
                    assisters.append(name)
            if assisters:
                match[1]["Assisters"] = assisters
    return [event for _t, event in kept]


# What the live-client data cannot give us, recorded in the
# events JSON so commentary knows to read it from the HUD
# footage instead of inventing numbers.
TIMELINE_UNAVAILABLE = [
    "全プレイヤーの所持ゴールド（取得できるのはactiveplayer分のみ）",
    "チームゴールド合計",
    "スキル／サモナースペルのクールダウン残り秒（HUD映像で確認）",
    "ワード位置・視界範囲（ミニマップ映像で確認）",
]


def timeline_sample_from(playerlist, activeplayer, gamestats,
                         fallback_time=0.0):
    """One timeline sample from live-client payloads (pure).

    Items / scores / level / dead state for every player, plus
    the active player's current gold (the only gold the API
    exposes).  Item display names are kept as reported.
    """
    try:
        t = float((gamestats or {}).get("gameTime") or fallback_time)
    except (TypeError, ValueError):
        t = float(fallback_time or 0)
    players = []
    for row in playerlist or []:
        if not isinstance(row, dict):
            continue
        items = []
        for item in row.get("items") or []:
            if isinstance(item, dict):
                name = (item.get("displayName")
                        or item.get("rawDisplayName") or "")
                if name:
                    count = item.get("count") or 1
                    items.append(name if count == 1
                                 else f"{name}×{count}")
        scores = row.get("scores") or {}
        players.append({
            "name": row.get("summonerName") or "",
            "champion": row.get("championName") or "",
            "team": row.get("team") or "",
            "level": row.get("level"),
            "is_dead": bool(row.get("isDead")),
            "respawn_timer": row.get("respawnTimer"),
            "items": items,
            "kills": scores.get("kills"),
            "deaths": scores.get("deaths"),
            "assists": scores.get("assists"),
            "creep_score": scores.get("creepScore"),
            "ward_score": scores.get("wardScore"),
        })
    active = activeplayer or {}
    gold = active.get("currentGold")
    return {
        "time": round(t, 1),
        "players": players,
        "active_player": active.get("summonerName") or "",
        "active_current_gold": gold,
    }


def fetch_timeline_sample(api, fallback_time=0.0):
    return timeline_sample_from(api.playerlist(),
                                api.activeplayer(),
                                api.gamestats(),
                                fallback_time=fallback_time)


class ScanCollector:
    """Collect events + timeline while something else plays.

    Aimin (2026-12-14): scan and filming must happen in the
    same single playback, not scan-then-film (two passes).
    The filming loop therefore polls this collector while the
    game-side recording (or realtime capture) runs: eventdata
    is cumulative, so each poll keeps the latest full snapshot
    and dedupe_events() collapses re-fired copies at the end.
    Timeline samples are taken every ~4 match-seconds, exactly
    as in the standalone scan.
    """

    def __init__(self):
        self.collected = []
        self.timeline = []
        self.timeline_errors = []
        self.last_sample_time = -999.0
        self.max_time_seen = 0.0
        self.poll_count = 0
        self.poll_errors = []

    def collect(self, api):
        snapshot = [e for e in api.eventdata()
                    if isinstance(e, dict)]
        if len(snapshot) >= len(self.collected):
            self.collected[:] = snapshot
        else:
            self.collected.extend(snapshot)

    def sample_timeline(self, api, t):
        if t - self.last_sample_time < 4.0:
            return
        self.last_sample_time = t
        try:
            self.timeline.append(fetch_timeline_sample(api, t))
        except Exception as exc:
            if len(self.timeline_errors) < 3:
                self.timeline_errors.append(str(exc))

    def poll(self, api, t=None):
        """One simultaneous-scan poll; returns playback time.

        Never raises: a transient live-client hiccup must not
        kill the recording running beside it.  Errors are kept
        for the log / coverage check instead.
        """
        self.poll_count += 1
        try:
            self.collect(api)
            if t is None:
                t = float(api.playback().get("time") or 0)
            t = float(t or 0)
            self.max_time_seen = max(self.max_time_seen, t)
            self.sample_timeline(api, t)
            return t
        except Exception as exc:
            if len(self.poll_errors) < 3:
                self.poll_errors.append(str(exc))
            return float(t or 0)

    def coverage_ok(self, length):
        """Did the simultaneous polls actually see the match?

        Game-side recording drives the replay internally; if
        the live-client feed did not advance with it, events /
        timeline would be missing and the caller must fall back
        to a standalone scan rather than ship an empty JSON.
        """
        if not self.collected:
            return False
        if self.max_time_seen < float(length) - 5.0:
            # Playback clock never reported near the end: the
            # event snapshot may still be complete (cumulative
            # feed fetched after recording), so accept it only
            # when events reach near the end of the match.
            latest = max(
                (float(e.get("EventTime") or 0)
                 for e in self.collected), default=0.0)
            if latest < float(length) * 0.8:
                return False
        return True

    def finish(self, length):
        events = dedupe_events(self.collected)
        return ScanResult(events=events, length=float(length),
                          complete=True,
                          total_events=len(events),
                          timeline=self.timeline,
                          timeline_errors=self.timeline_errors)


def scan_match(api, progress=lambda *a: None, stop=None,
               speed=8.0, poll_seconds=0.5):
    """Play the replay at high speed and collect every event.

    Own scan: seek to the start, play at ``speed``x, poll the
    event feed (cumulative) and the playback clock until the end,
    then leave the replay paused at 1x.  ``progress(percent)`` is
    called as the clock advances.
    """
    state = api.playback()
    length = float(state.get("length") or 0)
    if length <= 0:
        raise ReplayApiError("リプレイの長さを取得できませんでした")
    api.set_playback(time=0.0, paused=True, speed=1.0)
    _wait_seek_settled(api, stop=stop)
    api.set_playback(paused=False, speed=float(speed))
    collector = ScanCollector()
    deadline = time.monotonic() + length / float(speed) + 180.0
    last_time = -1.0
    stalled_since = None
    try:
        while True:
            if stop is not None and stop.is_set():
                raise ReplayApiError("CANCELLED_NO_RETRY")
            if time.monotonic() > deadline:
                raise ReplayApiError(
                    "スキャンがタイムアウトしました"
                    f"（再生位置 {last_time:.0f}/{length:.0f}秒）")
            pb = api.playback()
            t = float(pb.get("time") or 0)
            collector.poll(api, t)
            progress(min(100.0, 100.0 * t / length) if length else 0.0)
            if t >= length - 0.5:
                break
            if pb.get("paused") and t > 0 and abs(t - last_time) < 0.01:
                # Paused mid-scan (user or client): resume once,
                # then give up loudly instead of hanging.
                if stalled_since is None:
                    stalled_since = time.monotonic()
                    api.set_playback(paused=False, speed=float(speed))
                elif time.monotonic() - stalled_since > 20.0:
                    raise ReplayApiError(
                        "スキャン中に再生が止まりました"
                        f"（{t:.0f}/{length:.0f}秒）")
            else:
                stalled_since = None
            last_time = t
            time.sleep(poll_seconds)
        # Final cumulative fetch at the end of the match.
        collector.poll(api, length)
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass
    if not collector.collected and collector.poll_errors:
        raise ReplayApiError(
            "イベントを取得できませんでした："
            + "／".join(collector.poll_errors))
    progress(100.0)
    return collector.finish(length)


def _wait_seek_settled(api, stop=None, timeout=20.0,
                       poll_seconds=0.25):
    """Wait until the client reports it is no longer seeking."""
    deadline = time.monotonic() + timeout
    while True:
        if stop is not None and stop.is_set():
            raise ReplayApiError("CANCELLED_NO_RETRY")
        pb = api.playback()
        if pb.get("seeking") is not True:
            return pb
        if time.monotonic() > deadline:
            raise ReplayApiError(
                "リプレイのシークが終わりませんでした"
                f"（再生位置 {pb.get('time')}秒）")
        time.sleep(poll_seconds)
