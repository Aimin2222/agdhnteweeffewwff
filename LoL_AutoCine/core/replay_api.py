# -*- coding: utf-8 -*-
"""Riot 公式 Replay API / Live Client Data API の薄いクライアント (127.0.0.1:2999)。

fix26 hardening: response bodies are size-capped, malformed JSON and
wrong-typed payloads raise ReplayApiError instead of being silently
treated as empty, and a GET whose keep-alive connection broke is
retried exactly once on a fresh connection (a POST is never resent:
it may already have been applied before the socket broke).
"""
from __future__ import annotations
import json
import math
import ssl
import time
import urllib.request
import urllib.error
import http.client
from urllib.parse import urlsplit
import threading
from typing import Any, Optional


class ReplayApiError(Exception):
    pass


class ReplayConnectionError(ReplayApiError):
    """The Replay API connection itself broke (client gone / crashed).

    Distinct from an HTTP error response: on the real machine this is
    what a LoL client crash looks like from the API side, e.g.
    "GET /replay/playback -> Remote end closed connection without
    response".  Callers convert it to CONNECTION_LOST_MESSAGE so the
    user sees Japanese guidance instead of the raw English exception.
    """


CONNECTION_LOST_MESSAGE = (
    "リプレイとの接続が切れました。LoLクライアントが落ちていないか"
    "確認して、リプレイを再生し直してからもう一度試してください。"
    "dor.ggなどの録画アプリが起動しているとリプレイが落ちる場合が"
    "あるので、その場合は録画アプリを終了してから再試行してください")

_CONNECTION_PATTERNS = (
    "remote end closed connection",
    "remote disconnected",
    "connection refused",
    "connection reset",
    "connection aborted",
    "broken pipe",
    "eof occurred",
    "timed out",
    "timeout",
    "urlopen error",
    "winerror 10054",
    "winerror 10061",
    "errno 104",
    "errno 111",
)

# Playback/render/playerlist/eventdata payloads are kilobytes.  The cap
# only stops a broken or hostile local endpoint from making us buffer
# an unbounded body; it is far above any real response.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


def is_connection_error(exc) -> bool:
    """True when exc means the Replay API connection broke.

    Covers ReplayConnectionError plus message patterns, so fakes and
    other layers that raise a plain ReplayApiError with a socket
    message are still recognised.
    """
    if isinstance(exc, ReplayConnectionError):
        return True
    text = str(exc).lower()
    return any(pattern in text for pattern in _CONNECTION_PATTERNS)


def connection_lost_message(exc) -> str:
    """Japanese guidance with the original exception kept for the log."""
    return f"{CONNECTION_LOST_MESSAGE}（{exc}）"


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _check_number_fields(payload: dict, fields, where: str,
                         allow_none: bool = False) -> None:
    for field in fields:
        if field in payload and not _is_number(payload[field]) \
                and not (allow_none and payload[field] is None):
            raise ReplayApiError(
                f"{where}: {field} が数値ではありません: {payload[field]!r}")


def _check_bool_fields(payload: dict, fields, where: str,
                       allow_none: bool = False) -> None:
    for field in fields:
        if field in payload and not isinstance(payload[field], bool) \
                and not (allow_none and payload[field] is None):
            raise ReplayApiError(
                f"{where}: {field} が真偽値ではありません: {payload[field]!r}")


def _check_str_fields(payload: dict, fields, where: str) -> None:
    for field in fields:
        if field in payload and payload[field] is not None \
                and not isinstance(payload[field], str):
            raise ReplayApiError(
                f"{where}: {field} が文字列ではありません: {payload[field]!r}")


def _check_vec3(payload: dict, field: str, where: str) -> None:
    if field not in payload or payload[field] is None:
        return
    vec = payload[field]
    if not isinstance(vec, dict) \
            or not all(_is_number(vec.get(axis)) for axis in ("x", "y", "z")):
        raise ReplayApiError(f"{where}: {field} が x/y/z 数値の辞書ではありません")


def _check_rgba(payload: dict, field: str, where: str) -> None:
    if field not in payload or payload[field] is None:
        return
    color = payload[field]
    if not isinstance(color, dict) \
            or not all(_is_number(color.get(axis))
                       for axis in ("r", "g", "b", "a")):
        raise ReplayApiError(
            f"{where}: {field} が r/g/b/a 数値の辞書ではありません")


# fix36-E: graphical render fields (LeagueDirector Render.fields,
# Riot's Replay API reference implementation): depth/height fog,
# depth of field, skybox and sun direction.  Types only here --
# value ranges are the caller's policy (montage_studio.render_fx
# clamps its modest defaults), because restoration must be able
# to write back whatever the client originally reported.
RENDER_FX_NUMBER_FIELDS = (
    "nearClip", "farClip",
    "skyboxRotation", "skyboxRadius", "skyboxOffset",
    "depthFogStart", "depthFogEnd", "depthFogIntensity",
    "heightFogStart", "heightFogEnd", "heightFogIntensity",
    "depthOfFieldCircle", "depthOfFieldWidth",
    "depthOfFieldNear", "depthOfFieldMid", "depthOfFieldFar",
)
RENDER_FX_BOOL_FIELDS = (
    "depthFogEnabled", "heightFogEnabled",
    "depthOfFieldEnabled", "depthOfFieldDebug",
    # fix41: visibility booleans in the render schema
    # (particles on/off is possible; per-name particle control
    # has no render field).  Types only, like the FX fields.
    "particles", "simulateAllParticlesWhileOffScreen",
    "environment", "characters", "banners",
    "champions", "minions", "fogOfWar",
)
RENDER_FX_COLOR_FIELDS = ("depthFogColor", "heightFogColor")


class ReplayAPI:
    def __init__(self, base: str = "https://127.0.0.1:2999", timeout: float = 3.0,
                 max_response_bytes: int = MAX_RESPONSE_BYTES):
        if not _is_number(timeout) or timeout <= 0:
            raise ReplayApiError(f"timeout が不正です: {timeout!r}")
        if not isinstance(max_response_bytes, int) \
                or isinstance(max_response_bytes, bool) \
                or max_response_bytes <= 0:
            raise ReplayApiError(
                f"max_response_bytes が不正です: {max_response_bytes!r}")
        self.base = base.rstrip("/")
        self.timeout = float(timeout)
        self.max_response_bytes = max_response_bytes
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # Riot の自己署名証明書 (ローカルのみ)
        self._lock = threading.RLock()
        # urllib.request sets Connection: close on each request. On the real
        # HTTPS Replay API that can mean a complete TCP/TLS handshake for every
        # 60Hz camera update, producing observed 100-240ms stalls. Reuse one
        # keep-alive connection instead. HTTP/1.0 servers may close responses;
        # those are transparently reopened on the next request.
        self._tls_context = ctx
        self._parsed_base = urlsplit(self.base)
        if self._parsed_base.scheme not in ("http", "https") \
                or not self._parsed_base.hostname:
            raise ReplayApiError(
                f"Replay API の接続先が不正です: {base!r}")
        self._conn = None

    def _open_connection(self):
        url = self._parsed_base
        if url.scheme == 'https':
            return http.client.HTTPSConnection(url.hostname, url.port or 443,
                                               context=self._tls_context, timeout=self.timeout)
        if url.scheme == 'http':
            return http.client.HTTPConnection(url.hostname, url.port or 80,
                                              timeout=self.timeout)
        raise ReplayApiError('Unsupported Replay API scheme: ' + str(url.scheme))

    def _drop_connection(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None

    def _req_once(self, method: str, path: str, data, headers):
        """One attempt. Returns (status, raw_bytes).

        Raises ReplayConnectionError for transport failures (the only
        retryable kind, and only for GET) and ReplayApiError for an
        over-size body.
        """
        if self._conn is None:
            self._conn = self._open_connection()
        try:
            prefix = self._parsed_base.path.rstrip('/')
            self._conn.request(method, prefix + path, body=data, headers=headers)
            response = self._conn.getresponse()
            status = response.status
            declared = response.getheader("Content-Length")
            if declared is not None:
                try:
                    declared_len = int(declared)
                except (TypeError, ValueError):
                    declared_len = None
                if declared_len is not None \
                        and declared_len > self.max_response_bytes:
                    self._drop_connection()
                    raise ReplayApiError(
                        f'{method} {path} -> 応答が大きすぎます '
                        f'({declared_len} bytes > {self.max_response_bytes})')
            # Read at most cap+1 so an endless/huge body cannot make
            # us buffer without bound; one extra byte proves overflow.
            raw = response.read(self.max_response_bytes + 1)
            if len(raw) > self.max_response_bytes:
                # Unread body remains: this connection cannot be reused.
                self._drop_connection()
                raise ReplayApiError(
                    f'{method} {path} -> 応答が大きすぎます '
                    f'(> {self.max_response_bytes} bytes)')
            # HTTP/1.0 and explicitly closed responses cannot be reused.
            if response.will_close:
                self._drop_connection()
            return status, raw
        except ReplayApiError:
            raise
        except (OSError, http.client.HTTPException) as exc:
            self._drop_connection()
            raise ReplayConnectionError(f'{method} {path} -> {exc}') from exc

    def _req(self, method: str, path: str, body: Optional[dict] = None) -> Any:
        if body is not None and not isinstance(body, dict):
            raise ReplayApiError(f'{method} {path} -> 送信内容が辞書ではありません')
        try:
            data = json.dumps(body, allow_nan=False).encode('utf-8') \
                if body is not None else None
        except (TypeError, ValueError) as exc:
            raise ReplayApiError(
                f'{method} {path} -> 送信内容をJSON化できません: {exc}') from exc
        headers = {'Accept': 'application/json'}
        if data is not None:
            headers['Content-Type'] = 'application/json'
        try:
            with self._lock:
                try:
                    status, raw = self._req_once(method, path, data, headers)
                except ReplayConnectionError:
                    if method != "GET":
                        # A failed POST must not be automatically
                        # retried: it may have succeeded on the server
                        # before the socket broke.
                        raise
                    # GET is idempotent, and the common cause is a
                    # stale keep-alive connection the server closed
                    # while idle.  Reconnect and retry exactly once.
                    status, raw = self._req_once(method, path, data, headers)
        except ReplayApiError:
            raise
        except Exception as exc:
            raise ReplayApiError(f'{method} {path} -> {exc}') from exc
        if status >= 400:
            raise ReplayApiError(f'{method} {path} -> HTTP {status}')
        if not raw:
            return None
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception as exc:
            # Never masquerade as an empty payload: callers would read
            # a corrupt response as "length 0 / no events".
            raise ReplayApiError(
                f'{method} {path} -> 応答JSONが不正です: {exc}') from exc

    def close(self) -> None:
        with self._lock:
            self._drop_connection()

    def get(self, path: str) -> Any:
        return self._req("GET", path)

    def post(self, path: str, body: dict) -> Any:
        return self._req("POST", path, body)

    # ---- high level (typed: wrong shapes raise ReplayApiError)
    def is_up(self) -> bool:
        try:
            self.get("/replay/playback")
            return True
        except ReplayApiError:
            return False

    def wait_ready(self, timeout: float = 120.0, interval: float = 1.5, stop=None) -> bool:
        if not _is_number(timeout) or timeout < 0 \
                or not _is_number(interval) or interval <= 0:
            raise ReplayApiError("wait_ready の timeout/interval が不正です")
        t0 = time.time()
        while time.time() - t0 < timeout:
            if stop is not None and stop.is_set():
                return False
            if self.is_up():
                return True
            time.sleep(interval)
        return False

    def playback(self) -> dict:
        r = self.get("/replay/playback")
        if r is None:
            return {}
        if not isinstance(r, dict):
            raise ReplayApiError(
                f"playback 応答が辞書ではありません: {type(r).__name__}")
        _check_number_fields(r, ("time", "length", "speed"), "playback",
                             allow_none=True)
        _check_bool_fields(r, ("paused", "seeking"), "playback",
                           allow_none=True)
        return {k: v for k, v in r.items() if v is not None}

    def set_playback(self, **kw) -> None:
        _check_number_fields(kw, ("time", "speed"), "set_playback")
        _check_bool_fields(kw, ("paused",), "set_playback")
        self.post("/replay/playback", kw)

    def render(self) -> dict:
        r = self.get("/replay/render")
        if r is None:
            return {}
        if not isinstance(r, dict):
            raise ReplayApiError(
                f"render 応答が辞書ではありません: {type(r).__name__}")
        # The real client returns None for flags it does not have
        # (observed 2026-12-12: interfaceQuests=None stopped filming
        # preparation).  None means "no value": accept it here and
        # drop the key below so consumers see it as absent.  Sending
        # (set_render) stays strict.
        _check_number_fields(r, ("fieldOfView",) + RENDER_FX_NUMBER_FIELDS,
                             "render", allow_none=True)
        _check_bool_fields(r, ("cameraAttached",) + RENDER_FX_BOOL_FIELDS,
                           "render", allow_none=True)
        _check_str_fields(r, ("cameraMode", "selectionName", "skyboxPath"),
                          "render")
        for field in ("cameraPosition", "selectionOffset",
                      "cameraRotation", "sunDirection"):
            _check_vec3(r, field, "render")
        for field in RENDER_FX_COLOR_FIELDS:
            _check_rgba(r, field, "render")
        for key, value in r.items():
            if key.startswith(("interface", "healthBar")) \
                    or key in ("floatingText", "outlineSelect", "outlineHover"):
                if value is not None and not isinstance(value, bool):
                    raise ReplayApiError(
                        f"render: {key} が真偽値ではありません: {value!r}")
        return {k: v for k, v in r.items() if v is not None}

    def set_render(self, **kw) -> None:
        _check_number_fields(kw, ("fieldOfView",) + RENDER_FX_NUMBER_FIELDS,
                             "set_render")
        _check_bool_fields(kw, ("cameraAttached",) + RENDER_FX_BOOL_FIELDS,
                           "set_render")
        _check_str_fields(kw, ("cameraMode", "selectionName", "skyboxPath"),
                          "set_render")
        for field in ("cameraPosition", "selectionOffset",
                      "cameraRotation", "sunDirection"):
            _check_vec3(kw, field, "set_render")
        for field in RENDER_FX_COLOR_FIELDS:
            _check_rgba(kw, field, "set_render")
        for key, value in kw.items():
            if key.startswith(("interface", "healthBar")) \
                    or key in ("floatingText", "outlineSelect", "outlineHover"):
                if not isinstance(value, bool):
                    raise ReplayApiError(
                        f"set_render: {key} が真偽値ではありません: {value!r}")
        self.post("/replay/render", kw)

    def playerlist(self) -> list:
        r = self.get("/liveclientdata/playerlist")
        if r is None:
            return []
        if not isinstance(r, list):
            raise ReplayApiError(
                f"playerlist 応答がリストではありません: {type(r).__name__}")
        for i, player in enumerate(r):
            if not isinstance(player, dict):
                raise ReplayApiError(
                    f"playerlist[{i}] が辞書ではありません")
            _check_str_fields(
                player,
                ("riotIdGameName", "riotIdTagLine", "riotId",
                 "summonerName", "championName", "rawChampionName", "team"),
                f"playerlist[{i}]")
        return r

    def events(self) -> list:
        r = self.get("/liveclientdata/eventdata")
        if r is None:
            return []
        if not isinstance(r, dict):
            raise ReplayApiError(
                f"eventdata 応答が辞書ではありません: {type(r).__name__}")
        events = r.get("Events", [])
        if not isinstance(events, list):
            raise ReplayApiError("eventdata: Events がリストではありません")
        for i, event in enumerate(events):
            if not isinstance(event, dict):
                raise ReplayApiError(f"eventdata: Events[{i}] が辞書ではありません")
            _check_str_fields(
                event, ("EventName", "KillerName", "VictimName"),
                f"eventdata Events[{i}]")
            _check_number_fields(
                event, ("EventTime",), f"eventdata Events[{i}]")
            if "EventID" in event and (
                    not isinstance(event["EventID"], int)
                    or isinstance(event["EventID"], bool)):
                raise ReplayApiError(
                    f"eventdata Events[{i}]: EventID が整数ではありません")
            if "Assisters" in event and event["Assisters"] is not None:
                assisters = event["Assisters"]
                if not isinstance(assisters, list) or not all(
                        isinstance(a, str) for a in assisters):
                    raise ReplayApiError(
                        f"eventdata Events[{i}]: Assisters が文字列リストではありません")
        return events

    def seek(self, t: float, wait: float = 6.0) -> float:
        """t 秒へシークし、seeking が終わるまで待って実際の時刻を返す。"""
        if not _is_number(t):
            raise ReplayApiError(f"seek 先が数値ではありません: {t!r}")
        if not _is_number(wait) or wait < 0:
            raise ReplayApiError(f"seek の wait が不正です: {wait!r}")
        self.set_playback(time=float(max(0.0, t)))
        t0 = time.time()
        pb: dict = {}
        while time.time() - t0 < wait:
            pb = self.playback()
            if not pb.get("seeking", False):
                break
            time.sleep(0.05)
        result = pb.get("time", t)
        return float(result) if _is_number(result) else float(t)
