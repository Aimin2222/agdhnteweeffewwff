"""Replay integration: load a ROFL, pick a player from 10, auto-scan kills.

Thin orchestration over the Trial's core.* (players / scanner / replay_api /
launcher / paths), which montage_studio already imports in live_capture.
No new dependencies. The planner is untouched: the integration point is the
scanned events_json (AC_MONTAGE_EVENT_EXPORT_V1), which prepare() eats
exactly as it eats collect_event_export's output (design section 7.1).

Two deliberate deviations from replay-integration-design.md, both forced by
the existing filming verification (live_capture.match_scan requires the
export to be the FULL match ChampionKill set, not only the planned
target's kills):

* The scan export always contains the FULL match event set; it is never
  filtered. The kill-list checkboxes exclude kills from the PLAN instead:
  ReplayFlow.excluded_event_ids() collects the unchecked event ids, the
  GUI passes them to produce()/prepare() as exclude_event_ids, and
  planner.impacts() skips them. The export stays full, so the filming
  identity check is unaffected.
* write_events_json overwrites an existing file ("w"), unlike
  collect_event_export's create-only ("x"). A re-scan of the same ROFL
  supersedes the previous scan file; refusing to overwrite would fail a
  re-scan with a confusing FileExistsError.

Thread rule (same as Studio._launch/poll): the heavy calls (fetch_players,
scan_match) run in a worker thread; progress returns through the Studio
message queue. Nothing in this module touches tkinter.
"""
from __future__ import annotations

import json
import math
import time
from pathlib import Path

from core.players import Player, parse_players
from core.replay_api import (
    ReplayAPI,
    ReplayApiError,
    connection_lost_message,
    is_connection_error,
)
from core.scanner import (
    DEFAULT_SCAN_SPEED,
    Kill,
    ScanResult,
    dedupe_normalized_events,
    filter_scanned_events,
    scan_kills,
)
from .planner import PlanError

EXPORT_SCHEMA = "AC_MONTAGE_EVENT_EXPORT_V1"
EXPORT_IDENTITY = "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED"
# Trial's _connect: wait up to 90s for the Replay API, then poll the
# playerlist up to 20x (1s apart) until at least 2 players are listed.
FETCH_READY_TIMEOUT = 90.0
FETCH_PLAYERLIST_ATTEMPTS = 20
FETCH_PLAYERLIST_INTERVAL = 1.0
EXPECTED_PLAYERS = 10


def display_aliases(player):
    """Human-readable alias list for the GUI aliases field.

    The raw (un-normalised) names: impacts() normalises them anyway, so
    they match exactly the set Player.aliases() returns. Empty and
    duplicate entries are dropped, order is stable.
    """
    out = []
    for alias in (player.name, player.riot_id, player.summoner,
                  player.champion, player.selection_name):
        if alias and alias not in out:
            out.append(alias)
    return out


def check_replay_prerequisites():
    """Pre-flight checks before launching a replay (design section 3.5).

    Returns a list of (ok, message). Advisory only: a failed check is
    shown to the user, but the launch is still attempted -- the
    association-launch fallback can start the client itself.
    """
    from core.paths import find_lol_dir, game_cfg_path, read_lockfile, replay_api_enabled
    checks = []
    lol_dir = find_lol_dir()
    if lol_dir is None:
        checks.append((False, "LoL のインストール先が見つかりません。LoL をインストールしてから、もう一度お試しください"))
        return checks
    checks.append((True, f"LoL を確認しました：{lol_dir}"))
    if read_lockfile(lol_dir) is None:
        checks.append((False, "LoL クライアントが起動していません。LoL クライアントを起動してログインしてから、もう一度「リプレイを読み込む」を押してください"))
    else:
        checks.append((True, "LoL クライアントが起動しています"))
    cfg = game_cfg_path(lol_dir)
    if not replay_api_enabled(cfg):
        checks.append((False, "リプレイ API が無効です（game.cfg に EnableReplayApi=1 が必要です）。有効にして LoL を再起動してください"))
    else:
        checks.append((True, "リプレイ API が有効です"))
    return checks


def list_recent_replays():
    """ROFL files in ~/Documents/League of Legends/Replays, newest first."""
    from core.paths import list_replays
    return list_replays()


def launch_replay(rofl_path):
    """Play a ROFL through the LoL client (Trial's watch_replay).

    Returns the launch method ("LCU", "クライアント直接起動..." or
    "関連付け起動..."; fallback successes carry the earlier failure
    reasons, and the association fallback warns about the Windows
    "which app" dialog). Raises PlanError with a clear reason when
    the file is missing or the replay cannot be started.
    """
    from core.launcher import watch_replay
    from core.paths import find_lol_dir
    rofl = Path(rofl_path)
    if not rofl.exists():
        raise PlanError(f"リプレイファイルが見つかりません：{rofl}")
    try:
        return watch_replay(find_lol_dir(), rofl)
    except (FileNotFoundError, RuntimeError, OSError) as e:
        raise PlanError(str(e)) from e


def fetch_players(api, stop=None):
    """Wait for the Replay API, then fetch and parse the player roster.

    Mirrors Trial's _connect: wait_ready(90s), then poll playerlist up
    to 20x (1s apart) until at least 2 players are listed. Returns
    (players, warning): warning is set when fewer than 10 players are
    listed (custom / bot game); the roster itself is still returned.
    Raises PlanError when the API never comes up or the roster cannot
    be read. ReplayApiError is converted so the GUI shows one error type.
    """
    try:
        if not api.wait_ready(timeout=FETCH_READY_TIMEOUT, stop=stop):
            if stop is not None and stop.is_set():
                raise PlanError("リプレイの読み込みを中止しました")
            raise PlanError("リプレイが読み込めませんでした。game.cfg のリプレイ API 設定を確認し、LoL を再起動してリプレイを再生してください")
        raw = []
        for _ in range(FETCH_PLAYERLIST_ATTEMPTS):
            raw = api.playerlist()
            if not isinstance(raw, list) or not all(
                    isinstance(p, dict) for p in raw):
                raise PlanError("プレイヤー一覧を取得できませんでした")
            if len(raw) >= 2:
                break
            time.sleep(FETCH_PLAYERLIST_INTERVAL)
        for player in raw:
            for field in ("riotIdGameName", "riotIdTagLine", "riotId",
                          "summonerName", "championName",
                          "rawChampionName", "team"):
                value = player.get(field)
                if value is not None and not isinstance(value, str):
                    raise PlanError("プレイヤー一覧を取得できませんでした")
        players = parse_players(raw)
    except ReplayApiError as e:
        if is_connection_error(e):
            raise PlanError(connection_lost_message(e)) from e
        raise PlanError(f"プレイヤー一覧を取得できませんでした：{e}") from e
    warning = None
    if len(players) < EXPECTED_PLAYERS:
        warning = "※10人未満です（カスタム／ボット戦の可能性）"
    return players, warning


def load_saved_scan(rofl_path, expected_length=None):
    """Load a complete saved scan export beside the ROFL, or None.

    The scan export (<ROFL-stem>.scan-events.json, scan_events_path's
    beside-the-ROFL location) survives app restarts, unlike the
    in-memory cache.  Reusing it avoids re-running the 8x scan --
    which on the real machine crashed the LoL client mid-playback
    even for a ROFL that had already been scanned successfully.

    Returns a ScanResult with reused=True only when the file is a
    complete, well-formed export whose length matches
    expected_length (the live replay length, same 0.05s tolerance as
    live_capture.match_scan).  Missing / corrupt / incomplete /
    length-mismatched files return None and the caller re-scans.
    Same-match verification is NOT skipped by reuse: the caller still
    compares roster and kills against the dor side as usual.
    """
    if not rofl_path:
        return None
    # A NaN/inf expected length must never "match": every NaN
    # comparison is False, so abs(length - nan) > 0.05 would pass.
    if expected_length is not None and (
            not isinstance(expected_length, (int, float))
            or isinstance(expected_length, bool)
            or not math.isfinite(expected_length)
            or expected_length <= 0):
        return None
    path = scan_events_path(rofl_path)
    try:
        if path.stat().st_size > 16 * 1024 * 1024:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != EXPORT_SCHEMA or data.get("complete") is not True:
        return None
    length = data.get("length")
    if not isinstance(length, (int, float)) or isinstance(length, bool) \
            or not math.isfinite(length) \
            or not 0 < float(length) <= 7200:
        return None
    length = float(length)
    if expected_length is not None \
            and abs(length - float(expected_length)) > 0.05:
        return None
    raw_events = data.get("events")
    if not isinstance(raw_events, list) or not raw_events:
        return None
    events = []
    for row in raw_events:
        if not isinstance(row, dict):
            return None
        event_id = row.get("event_id")
        event_time = row.get("time")
        killer = row.get("killer")
        victim = row.get("victim")
        assisters = row.get("assisters")
        if type(event_id) is not int or event_id < 0:
            return None
        if not isinstance(event_time, (int, float)) \
                or isinstance(event_time, bool) \
                or not math.isfinite(event_time) \
                or not 0 <= float(event_time) <= length + 1.0:
            return None
        if not isinstance(killer, str) or not killer.strip() \
                or not isinstance(victim, str) or not victim.strip():
            return None
        if not isinstance(assisters, list) \
                or not all(isinstance(a, str) for a in assisters):
            return None
        events.append({"event_id": event_id, "time": float(event_time),
                       "killer": killer, "victim": victim,
                       "assisters": list(assisters)})
    # A saved scan written before content dedupe existed can hold
    # every kill twice under different EventIDs (measured
    # 2026-12-11: 33 kills saved as 66).  Drop the copies instead of
    # rejecting the file and forcing a re-scan; the GUI logs how
    # many were removed.  Remaining duplicate EventIDs with
    # different content are genuinely corrupt: re-scan.
    events, removed = dedupe_normalized_events(events)
    if not events:
        return None
    if len({e["event_id"] for e in events}) != len(events):
        return None
    return ScanResult(len(events), [], length, True, events, reused=True,
                      duplicates_removed=removed)


def scan_partial_path(rofl_path):
    """Where mid-scan progress is kept, beside the ROFL."""
    rofl = Path(rofl_path)
    return rofl.with_name(rofl.stem + ".scan-partial.json")


def scan_match(api, progress=None, stop=None, rofl_path=None,
               scan_speed=DEFAULT_SCAN_SPEED):
    """Scan the whole match once, without a player filter (design 4.2).

    When rofl_path is given and a complete saved scan export beside
    the ROFL matches the live replay length, it is loaded and
    returned (reused=True) instead of re-running the 8x scan; the
    GUI logs the reuse.  Length mismatch / incomplete / corrupt
    saved files fall through to a fresh scan.

    scan_kills(api, player=None, event_mode="both") collects every
    ChampionKill event; the target filter is applied in memory later,
    so switching targets never re-scans. Only a complete scan is
    returned; a stopped or stalled scan raises PlanError and is never
    cached. ReplayApiError is converted to PlanError; a broken
    connection becomes Japanese guidance (the raw exception is kept
    in parentheses for the log).
    """
    if rofl_path:
        try:
            playback = api.playback()
        except ReplayApiError as e:
            if is_connection_error(e):
                raise PlanError(connection_lost_message(e)) from e
            raise PlanError(str(e)) from e
        raw_length = playback.get("length") \
            if isinstance(playback, dict) else None
        # NaN/inf/string length: not a usable live length.  Fall
        # through to scan_kills, which rejects it loudly, instead
        # of comparing a saved scan against NaN (always "matches").
        live_length = float(raw_length) if (
            isinstance(raw_length, (int, float))
            and not isinstance(raw_length, bool)
            and math.isfinite(raw_length)) else 0.0
        if live_length > 0:
            saved = load_saved_scan(rofl_path, live_length)
            if saved is not None:
                # Complete saved scan wins; any stale partial is moot.
                try:
                    scan_partial_path(rofl_path).unlink()
                except OSError:
                    pass
                if progress:
                    progress(100.0, saved.length, saved.length,
                             len(saved.events), len(saved.events))
                return saved
    try:
        # Mid-scan progress is kept beside the ROFL so a crash /
        # stop does not throw away the events already collected;
        # the next scan resumes from there (scanner partial_path).
        result = scan_kills(
            api, player=None, progress=progress, stop=stop,
            scan_speed=scan_speed, event_mode="both",
            partial_path=(scan_partial_path(rofl_path)
                          if rofl_path else None))
    except ReplayApiError as e:
        if is_connection_error(e):
            message = connection_lost_message(e)
            if rofl_path and scan_partial_path(rofl_path).exists():
                # Collected events are kept; the next scan resumes.
                message += ("。集めた分は保存してあるので、リプレイを"
                            "再生し直してスキャンを押すと、続きから"
                            "集めます")
            raise PlanError(message) from e
        raise PlanError(str(e)) from e
    if not result.complete:
        raise PlanError("スキャンが完了しませんでした。LoL を前面にして、もう一度スキャンしてください")
    return result


def filter_for_player(scan_result, player, include_assists=False):
    """Filter a (complete) scan to one player's kills, in memory.

    mode "kill" by default; "both" when assists are included. A player
    with 0 kills fails loudly with the player's name (design 4.4) --
    never an empty plan. With no player, the whole-match kill list is
    returned (one record per kill).
    """
    if scan_result is None or not getattr(scan_result, "complete", False):
        raise PlanError("スキャンが完了していません。先にスキャンしてください")
    mode = "both" if include_assists else "kill"
    kills = filter_scanned_events(scan_result.events, player, mode)
    if not kills:
        if player is None:
            raise PlanError("この試合にキルがありませんでした")
        name = player.name or player.summoner or "対象"
        if include_assists:
            raise PlanError(f"{name}のキル／アシストがこの試合にありませんでした。別の対象を選んでください")
        raise PlanError(f"{name}のキルがこの試合にありませんでした。別の対象を選ぶか、アシストも含めてください")
    return kills


def scan_events_path(rofl_path, output_path=None):
    """Where the scan export goes (design 7.4).

    Output MP4 decided: <output-stem>.scan-events.json next to it.
    Otherwise: <ROFL-stem>.scan-events.json next to the ROFL.
    """
    if output_path:
        out = Path(output_path)
        return out.with_name(out.stem + ".scan-events.json")
    rofl = Path(rofl_path)
    return rofl.with_name(rofl.stem + ".scan-events.json")


def write_events_json(scan_result, dest):
    """Write a scan as AC_MONTAGE_EVENT_EXPORT_V1, readable by scan_rows().

    The export always contains the FULL match ChampionKill set (see the
    module docstring: the filming identity check needs the full set).
    The file is overwritten on re-scan ("w", unlike collect_event_export's
    create-only "x"). Returns the written path.
    """
    if scan_result is None or not getattr(scan_result, "complete", False):
        raise PlanError("スキャンが完了していません。先にスキャンしてください")
    if not scan_result.events:
        raise PlanError("スキャン結果にイベントがありません")
    length = getattr(scan_result, "length", None)
    if not isinstance(length, (int, float)) or isinstance(length, bool) \
            or not math.isfinite(length) or not 0 < float(length) <= 7200:
        raise PlanError("スキャン結果の試合長が不正です")
    # Never persist a doubled event set: the saved file is reused
    # across restarts, so a duplicate written here would keep
    # failing same-match verification until manually deleted.
    # dedupe also drops type-invalid rows (NaN time, ...).
    events, _removed = dedupe_normalized_events(scan_result.events)
    if not events:
        raise PlanError("スキャン結果にイベントがありません")
    result = {"schema": EXPORT_SCHEMA, "complete": True,
              "length": float(scan_result.length),
              "events": [dict(e) for e in events],
              "identity": EXPORT_IDENTITY}
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with dest.open("w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, allow_nan=False)
    return dest


class ReplayFlow:
    """Headless state for the replay-integration simple flow (design 7.2).

    tkinter-independent, so GUI tests run headless. Holds the ROFL path,
    the player roster, the selected player, the (complete) scan cache and
    the kill-list checkbox state. The Studio GUI mirrors this state into
    its widgets; switching simple/detailed never touches it (design 1.6).
    """

    def __init__(self):
        self.rofl_path = None
        self.players = []
        self.players_warning = None
        self.selected = None
        self.scan_result = None
        self.include_assists = False
        # fix63 scene scope (see DorFlow.set_scene_scope):
        # standalone default is legacy kill-only; the GUI
        # sets "auto" (おまかせ) at startup.
        self.scene_scope = "kill"
        self._checked = {}  # event_id -> bool; unknown ids default checked
        self.same_match_confirmed = False
        self.status = ""

    def load_rofl(self, rofl_path):
        """A new ROFL invalidates the roster, selection and scan cache."""
        self.rofl_path = str(rofl_path)
        self.players = []
        self.players_warning = None
        self.selected = None
        self.scan_result = None
        self._checked = {}
        self.same_match_confirmed = False
        self.status = f"リプレイを読み込みました：{Path(rofl_path).name}"

    def set_players(self, players, warning=None):
        """Store a fetched roster. A new roster clears the selection and scan."""
        self.players = list(players)
        self.players_warning = warning
        self.selected = None
        self.scan_result = None
        self._checked = {}

    def select_player(self, player):
        """Select a player from the roster.

        Returns the display aliases for the GUI aliases field
        (project["player_aliases"], design 7.6). Selecting a new target
        resets the kill checkboxes (all checked by default).
        """
        self.selected = player
        self._checked = {}
        if player is None:
            return ""
        return ", ".join(display_aliases(player))

    def set_scan_result(self, result):
        """Cache a completed scan. Only complete scans are cached."""
        if result is None or not getattr(result, "complete", False):
            raise PlanError("スキャンが完了していません。先にスキャンしてください")
        self.scan_result = result
        self._checked = {}

    def clear_scan(self):
        self.scan_result = None
        self._checked = {}

    def filtered_kills(self):
        """The selected player's kills from the cached scan.

        Raises PlanError with the player's name when the target has 0
        kills (design 4.4). Empty when no scan or no target is selected.
        """
        if self.scan_result is None or self.selected is None:
            return []
        return filter_for_player(self.scan_result, self.selected,
                                 self.include_assists)

    def set_include_assists(self, include):
        # Legacy explicit toggle (see DorFlow).
        self.include_assists = bool(include)
        self.scene_scope = "kill_assist" if include else "kill"

    def set_scene_scope(self, scope):
        """fix63 場面の選び方 for the kill list.

        "auto" (おまかせ) lists assist scenes too so they can
        be unchecked/excluded; adoption is the planner's
        target-duration decision.  "kill" hides assists;
        "kill_assist" lists (and adopts) them all.
        """
        if scope not in ("auto", "kill", "kill_assist"):
            raise PlanError(
                "場面の選び方は auto（おまかせ）/ kill（キルだけ）/ "
                "kill_assist（キル＋アシスト）のいずれかです")
        self.scene_scope = scope
        self.include_assists = scope != "kill"

    def is_checked(self, event_id):
        return self._checked.get(event_id, True)

    def set_checked(self, event_id, checked):
        self._checked[event_id] = bool(checked)

    def checked_kills(self):
        return [k for k in self.filtered_kills() if self.is_checked(k.event_id)]

    def excluded_event_ids(self):
        """event_ids of the target's kills that are unchecked (excluded).

        The GUI passes this list to produce()/prepare() as
        exclude_event_ids, so the unchecked kills never enter the plan.
        The scan export file itself is NOT filtered (the filming
        identity check needs the full match set). Empty when no scan
        or no target is selected, and also when the target has no
        kills (the production itself then fails loudly in prepare()).
        """
        if self.scan_result is None or self.selected is None:
            return []
        try:
            kills = self.filtered_kills()
        except PlanError:
            return []
        return [k.event_id for k in kills if not self.is_checked(k.event_id)]

    def aliases_text(self):
        if self.selected is None:
            return ""
        return ", ".join(display_aliases(self.selected))

    def target_side(self):
        """BLUE/RED for the filming approval ledger (design 6.5).

        None when no target is selected.
        """
        if self.selected is None:
            return None
        return "BLUE" if self.selected.team == "ORDER" else "RED"

    def export_path(self, output_path=None):
        if self.rofl_path is None:
            return None
        return scan_events_path(self.rofl_path, output_path)


def detect_current_replay(api=None, game_id=None, recent=None):
    """Detect a replay already playing in the LoL client.

    The Replay API (127.0.0.1:2999) answers /replay/playback only
    while a replay is loaded; it does not name the ROFL file.  The
    file is identified by the LCU gameflow gameId matching the
    numeric tail of a recent ROFL filename.  When the id is
    unavailable, the newest ROFL is the candidate and the
    same-match verification (combined flow) is the proof -- never
    a silent guess presented as certain.

    Returns {running, rofl_path, basis, length} where basis is
    "lcu_game_id" / "latest_rofl" / None.  Injectable for tests.
    """
    own_api = api is None
    if own_api:
        api = ReplayAPI(timeout=2.0)
    try:
        try:
            playback = api.playback()
        except Exception:
            playback = None
    finally:
        if own_api:
            api.close()
    raw_length = playback.get("length") \
        if isinstance(playback, dict) else None
    # bool(NaN) is True: a NaN length must not read as "running".
    live_length = float(raw_length) if (
        isinstance(raw_length, (int, float))
        and not isinstance(raw_length, bool)
        and math.isfinite(raw_length) and raw_length > 0) else None
    running = live_length is not None
    if recent is None:
        try:
            recent = list_recent_replays()
        except Exception:
            recent = []
    recent = [Path(p) for p in recent]
    if game_id is None and running:
        try:
            from core.launcher import current_game_id
            from core.paths import find_lol_dir
            game_id = current_game_id(find_lol_dir())
        except Exception:
            game_id = None
    if running and game_id:
        for path in recent:
            if path.stem.endswith(str(game_id)):
                return {"running": True, "rofl_path": str(path),
                        "basis": "lcu_game_id",
                        "length": live_length}
    if recent:
        return {"running": running, "rofl_path": str(recent[0]),
                "basis": "latest_rofl",
                "length": live_length if running else None}
    return {"running": running, "rofl_path": None, "basis": None,
            "length": live_length if running else None}
