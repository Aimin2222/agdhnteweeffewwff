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
import time
from pathlib import Path

from core.players import Player, parse_players
from core.replay_api import ReplayAPI, ReplayApiError
from core.scanner import Kill, ScanResult, filter_scanned_events, scan_kills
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

    Returns the launch method ("LCU" or "関連付け起動"). Raises PlanError
    with a clear reason when the file is missing or the replay cannot be
    started.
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
            if len(raw) >= 2:
                break
            time.sleep(FETCH_PLAYERLIST_INTERVAL)
        players = parse_players(raw)
    except ReplayApiError as e:
        raise PlanError(f"プレイヤー一覧を取得できませんでした：{e}") from e
    warning = None
    if len(players) < EXPECTED_PLAYERS:
        warning = "※10人未満です（カスタム／ボット戦の可能性）"
    return players, warning


def scan_match(api, progress=None, stop=None):
    """Scan the whole match once, without a player filter (design 4.2).

    scan_kills(api, player=None, event_mode="both") collects every
    ChampionKill event; the target filter is applied in memory later,
    so switching targets never re-scans. Only a complete scan is
    returned; a stopped or stalled scan raises PlanError and is never
    cached. ReplayApiError (stall / no length) is converted to PlanError.
    """
    try:
        result = scan_kills(api, player=None, progress=progress, stop=stop,
                            event_mode="both")
    except ReplayApiError as e:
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
    result = {"schema": EXPORT_SCHEMA, "complete": True,
              "length": float(scan_result.length),
              "events": [dict(e) for e in scan_result.events],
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
        self.include_assists = bool(include)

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
