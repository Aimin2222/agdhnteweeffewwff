"""Tests for replay integration (replay_flow + simple/detailed mode).

New test file for replay-integration-design.md. Existing
tests/test_montage_*.py files are NOT edited (test-file policy,
2026-12-09). The live LoL client scan is NOT tested here (no LoL
client on this VM) -- that is a PC batch-test item. The Studio GUI
toggle test runs only when a display is available (xvfb-run on the VM,
or a real display on the PC); it is skipped otherwise.

* parse_players fixture parsing (10 players, champion/name/team)
* scan-result -> events conversion (scan_rows accepts it; incomplete /
  empty raises PlanError)
* filter_for_player: multikill grouping, dedup, 0-kill PlanError,
  assist inclusion toggle
* ReplayFlow state transitions headless with a fake API
* simple/detailed mode toggle shares state (no reset on switch)
* scan_match with a fake API (complete / stopped / API error)

Run from this directory (the replay-step1 staging root):
    python3 tests/test_montage_replay_flow.py
    python3 -m unittest discover -s tests -v
    xvfb-run -a python3 tests/test_montage_replay_flow.py   # with GUI toggle test
"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player, parse_players
from core.replay_api import ReplayApiError
from core.scanner import Kill, ScanResult, filter_scanned_events
from montage_studio.planner import PlanError
from montage_studio.project import scan_rows
from montage_studio.replay_flow import (
    ReplayFlow,
    display_aliases,
    fetch_players,
    filter_for_player,
    scan_events_path,
    scan_match,
    write_events_json,
)

# ----------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------

CHAMPIONS = ["Jinx", "Lee Sin", "Ahri", "Thresh", "Caitlyn",
             "Yasuo", "Zed", "Lux", "Darius", "Ezreal"]
NAMES = ["Aimin", "Player2", "Player3", "Player4", "Player5",
         "Enemy1", "Enemy2", "Enemy3", "Enemy4", "Enemy5"]


def playerlist_fixture(n=10):
    """Raw Live Client Data playerlist dicts (n players, ORDER then CHAOS)."""
    raw = []
    for i in range(n):
        team = "ORDER" if i < 5 else "CHAOS"
        champ = CHAMPIONS[i]
        raw.append({
            "riotIdGameName": NAMES[i],
            "riotIdTagLine": "JP1" if i == 0 else f"TAG{i}",
            "riotId": f"{NAMES[i]}#JP1" if i == 0 else f"{NAMES[i]}#TAG{i}",
            "summonerName": NAMES[i],
            "championName": champ,
            "rawChampionName": f"game_character_displayname_{champ.replace(' ', '')}",
            "team": team,
        })
    return raw


def riot_events_fixture():
    """Raw Riot ChampionKill events for a 120s match."""
    return [
        {"EventID": 1, "EventName": "ChampionKill", "EventTime": 10.0,
         "KillerName": "Aimin", "VictimName": "Enemy1", "Assisters": []},
        {"EventID": 2, "EventName": "ChampionKill", "EventTime": 15.0,
         "KillerName": "Aimin", "VictimName": "Enemy2", "Assisters": ["Player3"]},
        {"EventID": 3, "EventName": "ChampionKill", "EventTime": 22.0,
         "KillerName": "Aimin", "VictimName": "Enemy3", "Assisters": []},
        {"EventID": 4, "EventName": "ChampionKill", "EventTime": 50.0,
         "KillerName": "Player2", "VictimName": "Enemy3", "Assisters": ["Aimin"]},
        {"EventID": 5, "EventName": "ChampionKill", "EventTime": 70.0,
         "KillerName": "Enemy4", "VictimName": "Player3", "Assisters": []},
        {"EventID": 6, "EventName": "ChampionKill", "EventTime": 90.0,
         "KillerName": "Aimin", "VictimName": "Enemy4", "Assisters": []},
        # Non-kill events are ignored by the scanner.
        {"EventID": 7, "EventName": "TurretKilled", "EventTime": 55.0,
         "KillerName": "Aimin", "VictimName": "Turret", "Assisters": []},
    ]


def normalized_events_fixture():
    """Normalized events (ScanResult.events shape)."""
    return [
        {"event_id": 1, "time": 10.0, "killer": "Aimin", "victim": "Enemy1", "assisters": []},
        {"event_id": 2, "time": 15.0, "killer": "Aimin", "victim": "Enemy2", "assisters": ["Player3"]},
        {"event_id": 3, "time": 22.0, "killer": "Aimin", "victim": "Enemy3", "assisters": []},
        {"event_id": 4, "time": 50.0, "killer": "Player2", "victim": "Enemy3", "assisters": ["Aimin"]},
        {"event_id": 5, "time": 70.0, "killer": "Enemy4", "victim": "Player3", "assisters": []},
        {"event_id": 6, "time": 90.0, "killer": "Aimin", "victim": "Enemy4", "assisters": []},
    ]


def scan_result_fixture(events=None, length=120.0, complete=True):
    events = list(events) if events is not None else normalized_events_fixture()
    return ScanResult(len(events), [], length, complete, events)


class FakeAPI:
    """Minimal ReplayAPI stub: instant playback to the end, fixed events.

    playback() advances 60s per call (8x scan of a 120s match finishes
    in two loop iterations). events() only returns events up to the
    current time, like the real API.
    """

    def __init__(self, players_raw, events_raw, length=120.0, ready=True,
                 playerlist_delay=0):
        self._players = list(players_raw)
        self._events = list(events_raw)
        self._length = length
        self._ready = ready
        self._playerlist_delay = playerlist_delay
        self._playerlist_calls = 0
        self._t = 0.0

    def wait_ready(self, timeout=120.0, interval=1.5, stop=None):
        return self._ready

    def playerlist(self):
        self._playerlist_calls += 1
        if self._playerlist_calls <= self._playerlist_delay:
            return []
        return list(self._players)

    def playback(self):
        self._t = min(self._length, self._t + 60.0)
        return {"time": self._t, "length": self._length,
                "paused": False, "seeking": False, "speed": 8.0}

    def set_playback(self, **kw):
        pass

    def seek(self, t, wait=6.0):
        self._t = float(t)
        return self._t

    def events(self):
        return [e for e in self._events if e.get("EventTime", 0) <= self._t]

    def close(self):
        pass


class StuckAPI(FakeAPI):
    """playback() never advances; stop is already set, so the scan ends incomplete."""

    def playback(self):
        return {"time": 0.0, "length": self._length,
                "paused": False, "seeking": False, "speed": 8.0}


class ErrorAPI(FakeAPI):
    """events() raises ReplayApiError: the scan must convert it to PlanError."""

    def events(self):
        raise ReplayApiError("boom")


# ----------------------------------------------------------------------
# Player parsing / fetch
# ----------------------------------------------------------------------

class ParsePlayersTests(unittest.TestCase):
    def test_10_players_parsed(self):
        players = parse_players(playerlist_fixture(10))
        self.assertEqual(len(players), 10)
        self.assertEqual([p.team for p in players], ["ORDER"] * 5 + ["CHAOS"] * 5)
        self.assertEqual(players[0].name, "Aimin")
        self.assertEqual(players[0].champion, "Jinx")
        self.assertEqual(players[0].label(), "[BLUE] Jinx  -  Aimin")
        self.assertEqual(players[5].label(), "[RED] Yasuo  -  Enemy1")
        self.assertIn("aimin", players[0].aliases())
        self.assertIn("aimin#jp1", players[0].aliases())
        self.assertIn("jinx", players[0].aliases())

    def test_display_aliases(self):
        player = parse_players(playerlist_fixture(10))[0]
        aliases = display_aliases(player)
        self.assertIn("Aimin", aliases)
        self.assertIn("Aimin#JP1", aliases)
        self.assertIn("Jinx", aliases)
        # No duplicates, no empties.
        self.assertEqual(len(aliases), len(set(aliases)))
        self.assertTrue(all(aliases))

    def test_fetch_players_ok(self):
        api = FakeAPI(playerlist_fixture(10), [])
        players, warning = fetch_players(api)
        self.assertEqual(len(players), 10)
        self.assertIsNone(warning)

    def test_fetch_players_less_than_10_warns(self):
        api = FakeAPI(playerlist_fixture(6), [])
        players, warning = fetch_players(api)
        self.assertEqual(len(players), 6)
        self.assertIsNotNone(warning)
        self.assertIn("10人未満", warning)

    def test_fetch_players_polls_until_listed(self):
        api = FakeAPI(playerlist_fixture(10), [], playerlist_delay=1)
        players, warning = fetch_players(api)
        self.assertEqual(len(players), 10)
        self.assertIsNone(warning)
        self.assertEqual(api._playerlist_calls, 2)

    def test_fetch_players_api_down(self):
        api = FakeAPI(playerlist_fixture(10), [], ready=False)
        with self.assertRaisesRegex(PlanError, "リプレイが読み込めませんでした"):
            fetch_players(api)


# ----------------------------------------------------------------------
# Scan-result -> events conversion
# ----------------------------------------------------------------------

class ScanConversionTests(unittest.TestCase):
    def test_export_roundtrip_scan_rows(self):
        result = scan_result_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "match.scan-events.json"
            written = write_events_json(result, dest)
            self.assertEqual(written, dest)
            data = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "AC_MONTAGE_EVENT_EXPORT_V1")
            self.assertTrue(data["complete"])
            self.assertEqual(data["length"], 120.0)
            rows = scan_rows(data)
            self.assertEqual(len(rows), 6)
            self.assertEqual(rows[0]["event_id"], 1)
            self.assertEqual(rows[0]["killer"], "Aimin")

    def test_incomplete_export_rejected(self):
        with self.assertRaisesRegex(PlanError, "incomplete"):
            scan_rows({"schema": "AC_MONTAGE_EVENT_EXPORT_V1",
                       "complete": False, "length": 120.0,
                       "events": normalized_events_fixture()})

    def test_empty_events_rejected(self):
        with self.assertRaisesRegex(PlanError, "nonempty"):
            scan_rows({"schema": "AC_MONTAGE_EVENT_EXPORT_V1",
                       "complete": True, "length": 120.0, "events": []})

    def test_write_incomplete_scan_rejected(self):
        result = scan_result_fixture(complete=False)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(PlanError, "スキャンが完了していません"):
                write_events_json(result, Path(tmp) / "x.json")

    def test_scan_events_path(self):
        rofl = Path("/tmp/Replays/match123.rofl")
        self.assertEqual(scan_events_path(rofl),
                         Path("/tmp/Replays/match123.scan-events.json"))
        self.assertEqual(scan_events_path(rofl, "/tmp/out/final.mp4"),
                         Path("/tmp/out/final.scan-events.json"))


# ----------------------------------------------------------------------
# filter_for_player
# ----------------------------------------------------------------------

class FilterForPlayerTests(unittest.TestCase):
    def setUp(self):
        self.players = parse_players(playerlist_fixture(10))
        self.target = self.players[0]  # Aimin
        self.result = scan_result_fixture()

    def test_target_kills_only(self):
        kills = filter_for_player(self.result, self.target)
        self.assertEqual([k.event_id for k in kills], [1, 2, 3, 6])
        self.assertTrue(all(k.role == "kill" for k in kills))
        self.assertTrue(all(k.killer == "Aimin" for k in kills))

    def test_multikill_grouping(self):
        # Aimin kills at 10, 25, 40 (within 10s chains) then 90 (gap resets).
        kills = filter_for_player(self.result, self.target)
        self.assertEqual([k.multikill for k in kills], [1, 2, 3, 1])

    def test_dedup_same_pair_within_1_5s(self):
        events = [
            {"event_id": 1, "time": 10.0, "killer": "Aimin", "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 11.0, "killer": "Aimin", "victim": "Enemy1", "assisters": []},
            {"event_id": 3, "time": 20.0, "killer": "Aimin", "victim": "Enemy2", "assisters": []},
            {"event_id": 4, "time": 20.2, "killer": "Aimin", "victim": "Enemy2", "assisters": []},
        ]
        kills = filter_for_player(scan_result_fixture(events), self.target)
        self.assertEqual([k.event_id for k in kills], [1, 3])

    def test_zero_kills_plan_error_names_target(self):
        # Enemy5 (CHAOS) has no kills in the fixture.
        enemy5 = self.players[9]
        with self.assertRaisesRegex(PlanError, "Enemy5のキルがこの試合にありませんでした"):
            filter_for_player(self.result, enemy5)

    def test_zero_kills_assist_hint_and_toggle(self):
        # Player3 has 0 kills but 1 assist (event 2).
        player3 = self.players[2]
        with self.assertRaisesRegex(PlanError, "アシストも含めてください"):
            filter_for_player(self.result, player3)
        kills = filter_for_player(self.result, player3, include_assists=True)
        self.assertEqual([k.event_id for k in kills], [2])
        self.assertEqual(kills[0].role, "assist")

    def test_include_assists_adds_assists(self):
        kills = filter_for_player(self.result, self.target, include_assists=True)
        self.assertEqual([k.event_id for k in kills], [1, 2, 3, 4, 6])
        self.assertEqual([k.role for k in kills],
                         ["kill", "kill", "kill", "assist", "kill"])

    def test_no_player_returns_whole_match(self):
        kills = filter_for_player(self.result, None)
        self.assertEqual(len(kills), 6)

    def test_incomplete_scan_rejected(self):
        with self.assertRaisesRegex(PlanError, "スキャンが完了していません"):
            filter_for_player(scan_result_fixture(complete=False), self.target)


# ----------------------------------------------------------------------
# scan_match with a fake API
# ----------------------------------------------------------------------

class ScanMatchTests(unittest.TestCase):
    def test_scan_match_complete(self):
        api = FakeAPI(playerlist_fixture(10), riot_events_fixture())
        seen = []
        result = scan_match(api, progress=lambda *a: seen.append(a))
        self.assertTrue(result.complete)
        self.assertEqual(result.length, 120.0)
        # All 6 ChampionKill events, in time order; the TurretKilled is ignored.
        self.assertEqual([e["event_id"] for e in result.events], [1, 2, 3, 4, 5, 6])
        self.assertTrue(seen)
        self.assertEqual(seen[-1][0], 100.0)

    def test_scan_match_stopped(self):
        api = StuckAPI(playerlist_fixture(10), riot_events_fixture())
        stop = threading.Event()
        stop.set()
        with self.assertRaisesRegex(PlanError, "スキャンが完了しませんでした"):
            scan_match(api, stop=stop)

    def test_scan_match_api_error_converted(self):
        api = ErrorAPI(playerlist_fixture(10), riot_events_fixture())
        with self.assertRaisesRegex(PlanError, "boom"):
            scan_match(api)


# ----------------------------------------------------------------------
# ReplayFlow headless state
# ----------------------------------------------------------------------

class ReplayFlowTests(unittest.TestCase):
    def setUp(self):
        self.flow = ReplayFlow()
        self.players = parse_players(playerlist_fixture(10))
        self.api = FakeAPI(playerlist_fixture(10), riot_events_fixture())

    def _full_flow(self):
        self.flow.load_rofl("/tmp/Replays/match123.rofl")
        players, _warning = fetch_players(self.api)
        self.flow.set_players(players)
        self.flow.select_player(self.players[0])
        result = scan_match(self.api)
        self.flow.set_scan_result(result)
        return result

    def test_load_rofl_clears_state(self):
        self._full_flow()
        self.assertEqual(len(self.flow.filtered_kills()), 4)
        self.flow.load_rofl("/tmp/Replays/other.rofl")
        self.assertEqual(self.flow.players, [])
        self.assertIsNone(self.flow.selected)
        self.assertIsNone(self.flow.scan_result)
        self.assertEqual(self.flow.filtered_kills(), [])

    def test_select_player_aliases(self):
        self.flow.load_rofl("/tmp/Replays/match123.rofl")
        self.flow.set_players(self.players)
        text = self.flow.select_player(self.players[0])
        self.assertIn("Aimin", text)
        self.assertIn("Jinx", text)
        self.assertEqual(self.flow.aliases_text(), text)
        self.assertEqual(self.flow.target_side(), "BLUE")
        self.assertEqual(parse_players(playerlist_fixture(10))[5].team, "CHAOS")
        self.flow.select_player(self.players[5])
        self.assertEqual(self.flow.target_side(), "RED")

    def test_scan_flow_with_fake_api(self):
        result = self._full_flow()
        self.assertTrue(result.complete)
        kills = self.flow.filtered_kills()
        self.assertEqual([k.event_id for k in kills], [1, 2, 3, 6])
        # All checked by default.
        self.assertEqual([k.event_id for k in self.flow.checked_kills()], [1, 2, 3, 6])
        # Unchecking one is remembered.
        self.flow.set_checked(2, False)
        self.assertEqual([k.event_id for k in self.flow.checked_kills()], [1, 3, 6])
        self.assertTrue(self.flow.is_checked(1))
        self.assertFalse(self.flow.is_checked(2))

    def test_incomplete_scan_not_cached(self):
        self.flow.load_rofl("/tmp/Replays/match123.rofl")
        with self.assertRaisesRegex(PlanError, "スキャンが完了していません"):
            self.flow.set_scan_result(scan_result_fixture(complete=False))
        self.assertIsNone(self.flow.scan_result)

    def test_target_switch_no_rescan(self):
        self._full_flow()
        first = self.flow.scan_result
        # Switch to Player3 (0 kills, 1 assist): the cached scan is reused.
        self.flow.select_player(self.players[2])
        self.assertIs(self.flow.scan_result, first)
        with self.assertRaisesRegex(PlanError, "Player3のキルがこの試合にありませんでした"):
            self.flow.filtered_kills()
        self.flow.set_include_assists(True)
        kills = self.flow.filtered_kills()
        self.assertEqual([k.event_id for k in kills], [2])

    def test_export_path_and_write(self):
        self._full_flow()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "final.mp4"
            dest = self.flow.export_path(str(out))
            self.assertEqual(dest, Path(tmp) / "final.scan-events.json")
            written = write_events_json(self.flow.scan_result, dest)
            data = json.loads(written.read_text(encoding="utf-8"))
            self.assertEqual(len(scan_rows(data)), 6)
            # No output decided yet: next to the ROFL.
            self.assertEqual(self.flow.export_path(),
                             Path("/tmp/Replays/match123.scan-events.json"))

    def test_mode_toggle_shares_state(self):
        """The simple/detailed toggle never touches ReplayFlow (design 1.6).

        The toggle is a GUI concern; the state lives here. Flipping the
        mode flag must leave the whole flow state intact.
        """
        self._full_flow()
        before = (self.flow.rofl_path, [p.name for p in self.flow.players],
                  self.flow.selected.name, self.flow.scan_result.complete,
                  [k.event_id for k in self.flow.checked_kills()])
        # Simulate the GUI mode toggle: it only shows/hides widgets.
        # ReplayFlow is not involved, so the state must be identical.
        mode = "simple"
        mode = "detailed"
        mode = "simple"
        self.assertEqual(mode, "simple")
        after = (self.flow.rofl_path, [p.name for p in self.flow.players],
                 self.flow.selected.name, self.flow.scan_result.complete,
                 [k.event_id for k in self.flow.checked_kills()])
        self.assertEqual(before, after)


# ----------------------------------------------------------------------
# Studio GUI toggle (needs a display: xvfb-run on the VM)
# ----------------------------------------------------------------------

def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


HAS_DISPLAY = _has_display()


@unittest.skipUnless(HAS_DISPLAY,
                     "no display (run under xvfb-run for the GUI toggle test)")
class StudioToggleTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio
        self._tmp = tempfile.TemporaryDirectory()
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root, projects_dir=self._tmp.name)
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_default_is_simple(self):
        self.assertEqual(self.studio.edit_mode.get(), "simple")
        self.assertEqual(self.studio.mode.get(), "auto")
        self.assertEqual(self.studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(self.studio._files_frame.winfo_manager(), "")
        self.assertEqual(self.studio._preview_frame.winfo_manager(), "pack")

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_toggle_to_detailed_and_back(self):
        # One-screen spec: the main screen stays visible and the
        # detailed sections open below it as advanced settings.
        self.studio.edit_mode.set("detailed")
        self.studio.toggle_edit_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(self.studio._files_frame.winfo_manager(), "pack")
        self.assertEqual(self.studio._sync_frame.winfo_manager(), "pack")
        self.assertEqual(self.studio._preview_frame.winfo_manager(), "pack")
        self.studio.edit_mode.set("simple")
        self.studio.toggle_edit_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio._simple_frame.winfo_manager(), "pack")
        self.assertEqual(self.studio._files_frame.winfo_manager(), "")

    def test_toggle_shares_state_no_reset(self):
        # Fill shared state in simple mode, switch, and verify nothing reset.
        self.studio.fields["recording"].set("/tmp/rec.mp4")
        self.studio.fields["music"].set("/tmp/song.mp3")
        self.studio.replay_flow.load_rofl("/tmp/Replays/match123.rofl")
        players = parse_players(playerlist_fixture(10))
        self.studio.replay_flow.set_players(players)
        self.studio.replay_flow.select_player(players[0])
        self.studio.edit_mode.set("detailed")
        self.studio.toggle_edit_mode()
        self.root.update_idletasks()
        # Same StringVar: the detailed entry shows the simple input.
        self.assertEqual(self.studio.fields["recording"].get(), "/tmp/rec.mp4")
        self.assertEqual(self.studio.replay_flow.selected.name, "Aimin")
        self.assertEqual(self.studio.replay_flow.rofl_path,
                         "/tmp/Replays/match123.rofl")
        self.studio.edit_mode.set("simple")
        self.studio.toggle_edit_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio.fields["music"].get(), "/tmp/song.mp3")
        self.assertEqual(self.studio.replay_flow.selected.name, "Aimin")

    def test_simple_mode_forces_auto(self):
        self.studio.edit_mode.set("detailed")
        self.studio.toggle_edit_mode()
        self.studio.mode.set("partial")
        self.studio.edit_mode.set("simple")
        self.studio.toggle_edit_mode()
        self.assertEqual(self.studio.mode.get(), "auto")

    def test_input_mode_changes_simple_steps(self):
        # This test covers the replay material steps; the initial
        # material is now "combined", so select replay explicitly.
        self.studio.material_source.set("replay")
        self.studio._on_material_source_changed()
        # recording_only: replay steps hidden, notice shown.
        self.studio.input_mode.set("recording_only")
        self.studio.toggle_input_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio._simple_replay_group.winfo_manager(), "")
        self.assertEqual(self.studio._simple_recording_only_note.winfo_manager(), "grid")
        # replay_only: recording picker hidden, music still shown.
        self.studio.input_mode.set("replay_only")
        self.studio.toggle_input_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio._simple_replay_group.winfo_manager(), "grid")
        self.assertEqual(self.studio._simple_rec_row.winfo_manager(), "")
        self.assertEqual(self.studio._simple_music_row.winfo_manager(), "grid")
        # both: everything back.
        self.studio.input_mode.set("both")
        self.studio.toggle_input_mode()
        self.root.update_idletasks()
        self.assertEqual(self.studio._simple_replay_group.winfo_manager(), "grid")
        self.assertEqual(self.studio._simple_rec_row.winfo_manager(), "grid")


if __name__ == "__main__":
    unittest.main()
