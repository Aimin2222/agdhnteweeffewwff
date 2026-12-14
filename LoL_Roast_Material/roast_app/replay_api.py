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


@dataclass
class Player:
    """One player in the open replay (own shape, no montage types)."""
    name: str = ""              # summoner name (event feed name)
    riot_id: str = ""
    champion: str = ""          # display champion name
    champion_raw: str = ""      # e.g. Aphelios (file naming)
    team: str = ""              # ORDER / CHAOS as reported
    selection_name: str = ""    # name the camera attaches by

    def aliases(self):
        out = set()
        for value in (self.name, self.riot_id, self.champion,
                      self.champion_raw, self.selection_name):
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
        players.append(Player(
            name=name,
            riot_id=str(row.get("riotId") or row.get("riotIdGameName")
                        or ""),
            champion=champion or _champion_raw(row),
            champion_raw=_champion_raw(row),
            team=str(row.get("team") or ""),
            # The camera attaches by summoner name in the replay UI
            # (readback on the PC confirmed selectionName=<name>).
            selection_name=name,
        ))
    if not players:
        raise ReplayApiError(
            "プレイヤー一覧を取得できませんでした。"
            "リプレイが開いているか確認してください")
    warning = ""
    if len(players) != 10:
        warning = f"プレイヤーが{len(players)}人しか取得できませんでした"
    return players, warning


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
    events_by_id = {}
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
            for event in api.eventdata():
                if isinstance(event, dict):
                    key = event.get("EventID")
                    events_by_id[key if key is not None
                                   else len(events_by_id)] = event
            pb = api.playback()
            t = float(pb.get("time") or 0)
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
        for event in api.eventdata():
            if isinstance(event, dict):
                key = event.get("EventID")
                events_by_id[key if key is not None
                               else len(events_by_id)] = event
    finally:
        try:
            api.set_playback(paused=True, speed=1.0)
        except Exception:
            pass
    events = sorted(events_by_id.values(),
                    key=lambda e: float(e.get("EventTime") or 0))
    progress(100.0)
    return ScanResult(events=events, length=length, complete=True,
                      total_events=len(events))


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
