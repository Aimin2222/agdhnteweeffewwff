"""fix39: different-match replay guidance + music section clamp.

Synthetic fixtures only. Run from the staging root:
    xvfb-run -a python3 tests/test_montage_fix39_different_match.py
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
from montage_studio import desktop
from montage_studio.combined_flow import (
    DIFFERENT_MATCH_GUIDANCE, compare_rosters)
from montage_studio.project import _clamp_music_section

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}
RECORDING_NAME = "2026-01-01 10-00-00.mp4"


def _players(rows_by_team):
    out, slot = [], 0
    for team, rows in rows_by_team:
        for riot, champ in rows.items():
            name = riot.split("#")[0]
            out.append(Player(slot, name, riot, name, champ, team,
                              f"game_character_displayname_{champ}", champ))
            slot += 1
    return out


def dor_players():
    return _players((("ORDER", ORDER), ("CHAOS", CHAOS)))


def other_match_players():
    # A completely different match: five CHAOS players differ.
    chaos = {"Kim#011": "Kaisa", "Lou#012": "Lux", "Mia#013": "Milio",
             "Ned#014": "Nami", "Ora#015": "Orianna"}
    return _players((("ORDER", ORDER), ("CHAOS", chaos)))


class GuidanceTests(unittest.TestCase):
    def test_guidance_names_the_fix(self):
        roster = compare_rosters(dor_players(), other_match_players())
        self.assertFalse(roster.ok)
        self.assertIn("別の試合です", roster.guidance())
        self.assertIn("正しいリプレイを開くか", roster.guidance())
        self.assertEqual(
            DIFFERENT_MATCH_GUIDANCE,
            "起動中のリプレイは dor.ggフォルダと別の試合です。"
            "正しいリプレイを開くか、リプレイファイルを選んでください")

    def test_same_match_has_no_guidance(self):
        roster = compare_rosters(dor_players(), dor_players())
        self.assertTrue(roster.ok)
        self.assertEqual(roster.guidance(), "")


class MusicClampTests(unittest.TestCase):
    def test_section_past_end_is_clamped(self):
        start, sec, clamped = _clamp_music_section(100.0, 60.0, 120.0)
        self.assertTrue(clamped)
        self.assertLessEqual(start + sec, 120.0)
        self.assertGreaterEqual(sec, 4.0)

    def test_negative_and_tiny_section_is_clamped(self):
        start, sec, clamped = _clamp_music_section(-5.0, 1.0, 120.0)
        self.assertEqual((start, sec, clamped), (0.0, 4.0, True))

    def test_valid_section_unchanged(self):
        self.assertEqual(_clamp_music_section(10.0, 30.0, 120.0),
                         (10.0, 30.0, False))

    def test_short_song_used_whole(self):
        start, sec, clamped = _clamp_music_section(0.0, 30.0, 3.0)
        self.assertEqual((start, sec), (0.0, 3.0))
        self.assertTrue(clamped)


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
class DifferentMatchDesktopTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.recording = self.dir / RECORDING_NAME
        self.recording.write_bytes(b"synthetic")
        self.rofl = self.dir / "match.rofl"
        self.rofl.write_bytes(b"synthetic")
        total = {
            "playerList": {"ORDER": dict(ORDER), "CHAOS": dict(CHAOS)},
            "totalEvents": [
                {"EventID": 0, "EventName": "GameStart",
                 "EventTime": 0.02},
                {"EventID": 1, "EventName": "ChampionKill",
                 "EventTime": 100.0, "KillerName": "Aki",
                 "VictimName": "Fay", "Assisters": []},
                {"EventID": 2, "EventName": "GameEnd",
                 "EventTime": 600.0, "Result": "Win"},
            ],
            "playerPuuidMap": {},
        }
        clip = {
            RECORDING_NAME: {"clipData": {"eventType": "Full",
                                          "clipEndTime": 602.5},
                             "eventData": []},
            "basicGameData": {"summonerName": "Aki#001",
                              "champion": "Ahri", "matchId": 1,
                              "appVersion": "1.9.4"},
        }
        (self.dir / "TotalEvents.json").write_text(
            json.dumps(total), encoding="utf-8")
        (self.dir / "ClipEvents.json").write_text(
            json.dumps(clip), encoding="utf-8")
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root,
                             projects_dir=str(self.dir / "projects"))
        self.root.update_idletasks()
        self.warnings = []
        patcher = patch.object(
            desktop.messagebox, "showwarning",
            lambda t, m, **k: self.warnings.append((t, m)))
        patcher.start()
        self.addCleanup(patcher.stop)
        # Combined material + dor folder loaded (target auto = Aki).
        self.studio.material_source.set("combined")
        self.studio._on_material_source_changed()
        self.studio._start_dor_load(
            self.recording, self.dir / "TotalEvents.json",
            self.dir / "ClipEvents.json", duration=611.0)
        deadline = time.time() + 5
        while time.time() < deadline:
            self.root.update()
            self.studio.poll()
            if self.studio.dor_flow.export is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(self.studio.dor_flow.export)
        self.assertEqual(self.studio.dor_flow.selected.riot_id, "Aki#001")
        # A different match's replay is auto-loaded.
        studio = self.studio
        studio.replay_flow.load_rofl(self.rofl)
        studio.fields["replay"].set(str(self.rofl))
        studio.replay_flow.set_players(other_match_players())
        studio._simple_player_list.delete(0, "end")
        for player in studio.replay_flow.players:
            studio._simple_player_list.insert("end", player.label())
        studio._after_replay_players()
        self.root.update_idletasks()

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_guidance_shown_and_dor_target_kept(self):
        studio = self.studio
        self.assertIn("別の試合です", studio.combined_status.get())
        self.assertEqual(studio.dor_flow.selected.riot_id, "Aki#001")
        self.assertIsNone(studio.replay_flow.selected)
        self.assertIn("Aki", studio._simple_player_note.cget("text"))

    def test_clicking_other_match_player_keeps_target(self):
        studio = self.studio
        studio._simple_player_list.selection_set(9)
        studio._on_simple_player_selected()
        self.assertEqual(studio.dor_flow.selected.riot_id, "Aki#001")
        self.assertIsNone(studio.replay_flow.selected)
        self.assertTrue(any("別の試合です" in m
                            for _t, m in self.warnings))

    def test_scan_and_production_stop_before_work(self):
        studio = self.studio
        studio.start_scan()
        self.assertFalse(studio._scanning)
        self.assertTrue(any("別の試合です" in m
                            for _t, m in self.warnings))
        self.warnings.clear()
        captured = {}
        with patch.object(desktop, "produce",
                          lambda *a, **k: captured.update(k)):
            studio.start()
        self.assertEqual(captured, {})
        self.assertTrue(any("別の試合です" in m
                            for _t, m in self.warnings))


if __name__ == "__main__":
    unittest.main()
