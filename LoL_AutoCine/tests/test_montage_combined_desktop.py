"""Tests for combined dor+replay desktop path (step 1).

Synthetic fixtures only.  Run from the staging root:
    xvfb-run -a python3 tests/test_montage_combined_desktop.py
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import desktop

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}
RECORDING_NAME = "2026-01-01 10-00-00.mp4"
DURATION = 611.0


def total_events():
    return {
        "playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
        "totalEvents": [
            {"EventID": 0, "EventName": "GameStart", "EventTime": 0.02},
            {"EventID": 1, "EventName": "ChampionKill", "EventTime": 100.0,
             "KillerName": "Ben", "VictimName": "Fay",
             "Assisters": ["Aki"]},
            {"EventID": 2, "EventName": "ChampionKill", "EventTime": 200.0,
             "KillerName": "Aki", "VictimName": "Fay",
             "Assisters": ["Ben"]},
            {"EventID": 3, "EventName": "ChampionKill", "EventTime": 205.0,
             "KillerName": "Aki", "VictimName": "Gil", "Assisters": []},
            {"EventID": 4, "EventName": "GameEnd", "EventTime": 600.0,
             "Result": "Win"},
        ],
        "playerPuuidMap": {},
    }


def clip_events():
    return {
        RECORDING_NAME: {
            "clipData": {"eventType": "Full", "clipEndTime": 602.5},
            "eventData": [],
        },
        "basicGameData": {
            "summonerName": "Aki#001", "champion": "Ahri",
            "matchId": 12345, "appVersion": "1.9.4",
        },
    }


def replay_players():
    out = []
    slot = 0
    for team, rows in (("ORDER", ORDER), ("CHAOS", CHAOS)):
        for riot, champ in rows.items():
            name = riot.split("#")[0]
            out.append(Player(slot, name, riot, name, champ, team,
                              f"game_character_displayname_{champ}", champ))
            slot += 1
    return out


def scan_result(events=None):
    rows = events if events is not None else [
        {"event_id": 1, "time": 100.0, "killer": "Ben",
         "victim": "Fay", "assisters": ["Aki"]},
        {"event_id": 2, "time": 200.0, "killer": "Aki",
         "victim": "Fay", "assisters": ["Ben"]},
        {"event_id": 3, "time": 205.0, "killer": "Aki",
         "victim": "Gil", "assisters": []},
    ]
    return ScanResult(total_events=len(rows), kills=[], length=610.0,
                      complete=True, events=rows)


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


@unittest.skipUnless(HAS_DISPLAY, "no display (run under xvfb-run)")
class CombinedDesktopTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.recording = self.dir / RECORDING_NAME
        self.recording.write_bytes(b"synthetic")
        self.rofl = self.dir / "match.rofl"
        self.rofl.write_bytes(b"synthetic")
        self.music = self.dir / "song.wav"
        self.music.write_bytes(b"synthetic")
        self.output = self.dir / "out.mp4"
        (self.dir / "TotalEvents.json").write_text(
            json.dumps(total_events()), encoding="utf-8")
        (self.dir / "ClipEvents.json").write_text(
            json.dumps(clip_events()), encoding="utf-8")
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root,
                             projects_dir=str(self.dir / "projects"))
        self.root.update_idletasks()
        self.warnings = []
        self.confirm_calls = []
        self.confirm_answer = True
        for name, fake in (
                ("showwarning",
                 lambda t, m, **k: self.warnings.append((t, m))),
                ("askyesno",
                 lambda t, m, **k: (
                     self.confirm_calls.append((t, m)),
                     self.confirm_answer)[1])):
            patcher = patch.object(desktop.messagebox, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def _switch(self, material):
        self.studio.material_source.set(material)
        self.studio._on_material_source_changed()
        self.root.update_idletasks()

    def _load_dor(self):
        self.studio._start_dor_load(
            self.recording, self.dir / "TotalEvents.json",
            self.dir / "ClipEvents.json", duration=DURATION)
        deadline = time.time() + 5
        while time.time() < deadline:
            self.root.update()
            self.studio.poll()
            if self.studio.dor_flow.export is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(self.studio.dor_flow.export)
        self.root.update_idletasks()

    def _load_replay_side(self, players=None, scan=None):
        studio = self.studio
        studio.replay_flow.load_rofl(self.rofl)
        studio.fields["replay"].set(str(self.rofl))
        studio.replay_flow.set_players(players or replay_players())
        studio._simple_player_list.delete(0, "end")
        for player in studio.replay_flow.players:
            studio._simple_player_list.insert("end", player.label())
        studio._after_replay_players()
        if scan is not None:
            studio.replay_flow.scan_result = scan
        self.root.update_idletasks()

    def _setup_combined(self, scan=None):
        self._switch("combined")
        self._load_dor()
        self.assertEqual(self.studio.material_source.get(), "combined")
        self._load_replay_side(scan=scan if scan is not None
                               else scan_result())

    def _start_capturing(self):
        captured = {}

        def fake_produce(project, output, **kwargs):
            captured["project"] = project
            captured["output"] = output
            captured.update(kwargs)
            return {}

        self.studio.fields["music"].set(str(self.music))
        self.studio.fields["output"].set(str(self.output))
        with patch.object(desktop, "produce", fake_produce):
            self.studio._launch = lambda job: job(
                self.studio.stop, lambda s: None)
            self.studio.start()
        return captured

    def test_combined_shows_both_groups_and_verify(self):
        self._switch("combined")
        studio = self.studio
        self.assertEqual(studio._simple_dor_group.winfo_manager(), "grid")
        self.assertEqual(studio._simple_replay_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_combined_group.winfo_manager(),
                         "grid")
        self.assertEqual(studio._simple_rec_row.winfo_manager(), "")

    def test_verify_ok_then_one_shot_production(self):
        self._setup_combined()
        studio = self.studio
        self.assertIn("選手10人一致", studio.combined_status.get())
        # Target mapped from dor auto-selection to the replay roster.
        self.assertEqual(studio.replay_flow.selected.riot_id, "Aki#001")
        studio.start_combined_verify()
        self.assertTrue(studio.combined_state.verified)
        self.assertIn("OK", studio.combined_status.get())
        events = Path(studio.fields["events_json"].get())
        self.assertEqual(events.name,
                         "2026-01-01 10-00-00.combined-events.json")
        data = json.loads(events.read_text(encoding="utf-8"))
        self.assertEqual(data["length"], 610.0)
        self.assertEqual(data["canonical_events"], "dor")

        captured = self._start_capturing()
        # Step 2 design: simple combined default capture scope is the
        # "auto" (おまかせ) policy, replacing step 1's one-shot "first".
        self.assertEqual(captured["capture"]["scope"], "auto")
        self.assertTrue(captured["capture"]["confirmed_same_replay"])
        project = captured["project"]
        self.assertEqual(project["sync_method"], "COMBINED_DOR_JSON")
        self.assertEqual(project["replay"], str(self.rofl))
        self.assertEqual(project["events_json"], str(events))
        # Filming approval dialog was shown (never skipped) and
        # carries the verification summary.
        self.assertTrue(any("実機撮影" in t
                            for t, _m in self.confirm_calls))
        self.assertTrue(any("同じ試合の確認" in m
                            for _t, m in self.confirm_calls))

    def test_unverified_combined_stops_without_fallback(self):
        self._setup_combined()
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertTrue(any("同じ試合の確認" in m
                            for _t, m in self.warnings))

    def test_mismatched_kills_stop_combined(self):
        rows = scan_result().events
        rows[0] = dict(rows[0], killer="Cho")
        self._setup_combined(scan=scan_result(rows))
        self.studio.start_combined_verify()
        self.assertFalse(self.studio.combined_state.verified)
        self.assertTrue(any("自動で切り替えません" in m
                            for _t, m in self.warnings))
        captured = self._start_capturing()
        self.assertEqual(captured, {})

    def test_roster_mismatch_stops_before_scan(self):
        self._switch("combined")
        self._load_dor()
        players = replay_players()
        players[0] = Player(0, "Aki", "Aki#999", "Aki", "Ahri", "ORDER")
        self._load_replay_side(players=players, scan=scan_result())
        self.assertIn("不一致", self.studio.combined_status.get())
        self.studio.start_combined_verify()
        self.assertFalse(self.studio.combined_state.verified)

    def test_target_change_invalidates_verification(self):
        self._setup_combined()
        self.studio.start_combined_verify()
        self.assertTrue(self.studio.combined_state.verified)
        self.studio._dor_player_list.selection_clear(0, "end")
        self.studio._dor_player_list.selection_set(1)
        self.studio._on_dor_player_selected()
        self.assertFalse(self.studio.combined_state.verified)
        # Replay target followed the dor selection.
        self.assertEqual(self.studio.replay_flow.selected.riot_id,
                         "Ben#002")
        captured = self._start_capturing()
        self.assertEqual(captured, {})

    @unittest.skip("detailed editing UI removed 2026-12-11")
    def test_dor_only_capture_still_forbidden(self):
        self._switch("dor")
        self._load_dor()
        self.studio.edit_mode.set("detailed")
        self.studio.toggle_edit_mode()
        self.studio.capture_scope.set("first")
        captured = self._start_capturing()
        self.assertEqual(captured, {})
        self.assertTrue(self.warnings)


if __name__ == "__main__":
    unittest.main()
