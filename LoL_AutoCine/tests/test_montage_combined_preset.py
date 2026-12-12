"""Tests for combined preset / one-click / revision consistency (step 5).

Synthetic fixtures only.  Run from the staging root:
    xvfb-run -a python3 tests/test_montage_combined_preset.py
"""
import json
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import desktop, production
from montage_studio.oneclick import (
    load_preset, restore_values, save_preset, validate_preset_values)
from montage_studio.planner import PlanError

ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}
RECORDING_NAME = "2026-01-01 10-00-00.mp4"
DURATION = 611.0
CAPTURE = {"scope": "auto", "confirmed_same_replay": True,
           "confirmed_exclusive": True, "approved": {"BLUE": ["third"]}}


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


def scan_result():
    rows = [
        {"event_id": 1, "time": 100.0, "killer": "Ben",
         "victim": "Fay", "assisters": ["Aki"]},
        {"event_id": 2, "time": 200.0, "killer": "Aki",
         "victim": "Fay", "assisters": ["Ben"]},
        {"event_id": 3, "time": 205.0, "killer": "Aki",
         "victim": "Gil", "assisters": []},
    ]
    return ScanResult(total_events=len(rows), kills=[], length=610.0,
                      complete=True, events=rows)


class PresetValuesTests(unittest.TestCase):
    def test_combined_preset_round_trip(self):
        values = validate_preset_values({
            "material_source": "combined",
            "recording": "rec.mp4", "replay": "match.rofl",
            "dor_total_json": "TotalEvents.json",
            "dor_clip_json": "ClipEvents.json",
            "target_riot_id": "Aki#001", "include_assists": True,
            "excluded_event_ids": [3, 3, 1],
            "capture_scope": "auto", "effects_preset": "おまかせ",
            "music_section_auto": True})
        self.assertEqual(values["excluded_event_ids"], [3, 1])
        with tempfile.TemporaryDirectory() as tmp:
            path = save_preset(Path(tmp) / "p.json", values)
            loaded = load_preset(path)
        self.assertEqual(loaded, values)
        self.assertEqual(loaded["material_source"], "combined")

    def test_verification_and_approvals_never_restored(self):
        loaded = validate_preset_values({
            "material_source": "combined", "same_match": True,
            "combined_verified": True, "verified": True,
            "approved_blue": True, "approved": {"BLUE": ["third"]},
            "same_match_verification": {"ok": True}})
        self.assertFalse(loaded["same_match"])
        for key in ("combined_verified", "verified", "approved_blue",
                    "approved", "same_match_verification"):
            self.assertNotIn(key, loaded)

    def test_bad_material_and_excluded_raise(self):
        with self.assertRaises(ValueError):
            validate_preset_values({"material_source": "everything"})
        for bad in ("3", [True], [-1], [1.5], ["2"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_preset_values({"excluded_event_ids": bad})

    def test_legacy_preset_defaults(self):
        loaded = validate_preset_values({"recording": "rec.mp4"})
        self.assertEqual(loaded["material_source"], "")
        self.assertEqual(loaded["excluded_event_ids"], [])
        self.assertFalse(loaded["include_assists"])

    def test_missing_dor_json_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            rec = Path(tmp) / "rec.mp4"
            rec.write_bytes(b"x")
            values, missing = restore_values({
                "material_source": "combined",
                "recording": str(rec),
                "dor_total_json": str(Path(tmp) / "gone-total.json"),
                "dor_clip_json": str(Path(tmp) / "gone-clip.json")})
            self.assertEqual(missing,
                             ["dor_total_json", "dor_clip_json"])
            self.assertEqual(values["dor_total_json"], "")


class ProductionGuardTests(unittest.TestCase):
    def test_produce_dor_only_with_capture_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.mp4"
            project = {"schema": "AC_MONTAGE_PROJECT_V1",
                       "input_mode": "both", "sync_method": "DOR_JSON",
                       "recording": "rec.mp4", "music": "song.wav",
                       "events_json": "events.json",
                       "player_aliases": ["Aki"]}
            with self.assertRaises(PlanError) as ctx:
                production.produce(project, str(out), capture=CAPTURE)
            self.assertIn("dor.gg録画だけ", str(ctx.exception))
            self.assertFalse(out.exists())

    def test_revise_recapture_dor_only_parent_refused(self):
        @contextmanager
        def no_lock():
            yield

        old = {"project": {"input_mode": "both",
                           "sync_method": "DOR_JSON"}}
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text("{}", encoding="utf-8")
            with patch.object(production, "production_lock", no_lock), \
                    patch.object(production.media, "tools",
                                 lambda *a, **k: ("ffmpeg", "ffprobe")), \
                    patch.object(production, "_load_parent",
                                 lambda *a: (manifest, Path(tmp), old)):
                with self.assertRaises(PlanError) as ctx:
                    production.revise(
                        str(manifest), str(Path(tmp) / "new.mp4"),
                        0, 1, capture=dict(CAPTURE, scope="changed"))
            self.assertIn("部分修正では3D撮影はできません",
                          str(ctx.exception))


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
class CombinedPresetDesktopTests(unittest.TestCase):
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
        self.projects = self.dir / "projects"
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root, projects_dir=str(self.projects))
        self.root.update_idletasks()
        self.warnings = []
        self.confirm_calls = []
        for name, fake in (
                ("showwarning",
                 lambda t, m, **k: self.warnings.append((t, m))),
                ("askyesno",
                 lambda t, m, **k: (
                     self.confirm_calls.append((t, m)), True)[1])):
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
        self._wait_dor()

    def _wait_dor(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            self.root.update()
            self.studio.poll()
            if self.studio.dor_flow.export is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(self.studio.dor_flow.export)
        self.root.update_idletasks()

    def _setup_verified(self):
        self._switch("combined")
        self._load_dor()
        studio = self.studio
        studio.replay_flow.load_rofl(self.rofl)
        studio.fields["replay"].set(str(self.rofl))
        studio.replay_flow.set_players(replay_players())
        studio._simple_player_list.delete(0, "end")
        for player in studio.replay_flow.players:
            studio._simple_player_list.insert("end", player.label())
        studio._after_replay_players()
        studio.replay_flow.scan_result = scan_result()
        studio.fields["music"].set(str(self.music))
        studio.fields["output"].set(str(self.output))
        studio.start_combined_verify()
        self.assertTrue(studio.combined_state.verified)
        return studio

    def _combined_preset_values(self):
        studio = self._setup_verified()
        studio.dor_flow.set_checked(3, False)
        studio.replay_flow.set_checked(3, False)
        values = studio._collect_preset_values(str(self.output))
        return studio, validate_preset_values(values)

    def test_collect_combined_preset(self):
        _studio, values = self._combined_preset_values()
        self.assertEqual(values["material_source"], "combined")
        self.assertEqual(values["recording"], str(self.recording))
        self.assertEqual(values["replay"], str(self.rofl))
        self.assertEqual(values["dor_total_json"],
                         str(self.dir / "TotalEvents.json"))
        self.assertEqual(values["dor_clip_json"],
                         str(self.dir / "ClipEvents.json"))
        self.assertEqual(values["target_riot_id"], "Aki#001")
        self.assertEqual(values["excluded_event_ids"], [3])
        self.assertEqual(values["capture_scope"], "auto")
        self.assertEqual(values["effects_preset"], "おまかせ")
        self.assertTrue(values["music_section_auto"])
        self.assertFalse(values["same_match"])
        for key in ("combined_verified", "verified", "approved"):
            self.assertNotIn(key, values)

    def test_apply_same_materials_keeps_session_verification(self):
        studio, values = self._combined_preset_values()
        studio.dor_flow.set_checked(3, True)
        studio._apply_preset_values(values, analyze_music=False)
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertTrue(studio.combined_state.verified)
        self.assertFalse(studio.dor_flow.is_checked(3))
        self.assertEqual(studio.fields["events_json"].get(),
                         studio.combined_state.export_path)

    def test_apply_after_invalidate_requires_reverify(self):
        studio, values = self._combined_preset_values()
        studio._invalidate_combined("test")
        studio.dor_flow.set_checked(3, True)
        studio.dor_flow.set_checked(2, False)
        studio._apply_preset_values(values, analyze_music=False)
        self.assertTrue(studio.dor_flow.is_checked(2))
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertFalse(studio.combined_state.verified)
        self.assertIn("確認", studio.combined_status.get())
        self.assertEqual(studio.dor_flow.selected.riot_id, "Aki#001")
        self.assertFalse(studio.dor_flow.is_checked(3))
        self.assertFalse(studio.replay_flow.is_checked(3))

    def test_one_click_unverified_stops_with_guidance(self):
        studio, values = self._combined_preset_values()
        save_preset(self.projects / "_last.json", values)
        studio._invalidate_combined("test")
        captured = {}
        with patch.object(desktop, "produce",
                          lambda *a, **k: captured.update(k)):
            studio.start_one_click()
        self.assertEqual(captured, {})
        self.assertTrue(any("同じ試合の確認" in m
                            for _t, m in self.warnings))
        self.assertTrue(any("自動で切り替えません" in m
                            for _t, m in self.warnings))

    def test_one_click_verified_films_with_approval_dialog(self):
        studio, values = self._combined_preset_values()
        save_preset(self.projects / "_last.json", values)
        captured = {}

        def fake_produce(project, output, **kwargs):
            captured["project"] = project
            captured["output"] = output
            captured.update(kwargs)
            return {}

        studio._launch = lambda job: job(studio.stop, lambda s: None)
        before = len(self.confirm_calls)
        with patch.object(desktop, "produce", fake_produce):
            studio.start_one_click()
        self.assertEqual(captured["capture"]["scope"], "auto")
        self.assertEqual(captured["exclude_event_ids"], [3])
        self.assertTrue(captured["effects_auto"])
        self.assertEqual(captured["project"]["sync_method"],
                         "COMBINED_DOR_JSON")
        # Filming approval dialog is never skipped.
        self.assertGreater(len(self.confirm_calls), before)
        self.assertTrue(any("実機撮影" in t
                            for t, _m in self.confirm_calls[before:]))

    def test_apply_combined_preset_from_dor_material(self):
        studio, values = self._combined_preset_values()
        self._switch("dor")
        studio._invalidate_combined("test")
        studio._apply_preset_values(values, analyze_music=False)
        self.assertEqual(studio.material_source.get(), "combined")
        self.assertFalse(studio.combined_state.verified)

    def test_apply_dor_preset_from_combined_material(self):
        studio = self.studio
        self._switch("dor")
        self._load_dor()
        studio.fields["music"].set(str(self.music))
        values = validate_preset_values(
            studio._collect_preset_values(str(self.output)))
        self.assertEqual(values["material_source"], "dor")
        self.assertEqual(values["capture_scope"], "off")
        self._switch("combined")
        studio._apply_preset_values(values, analyze_music=False)
        self.assertEqual(studio.material_source.get(), "dor")
        self.assertFalse(studio._preset_manual_ok)
        self.assertIsNotNone(studio.dor_flow.export)

    def test_preset_reloads_dor_and_restores_target_exclusions(self):
        _studio, values = self._combined_preset_values()
        # Fresh session: nothing loaded yet.
        from montage_studio.desktop import Studio
        root2 = self.root
        fresh = Studio(root2, projects_dir=str(self.projects))
        self.studio = fresh
        with patch.object(
                Studio, "_probe_recording_duration",
                staticmethod(lambda recording: DURATION)):
            fresh._apply_preset_values(values, analyze_music=False)
            self.assertEqual(fresh.material_source.get(), "combined")
            self.assertFalse(fresh.combined_state.verified)
            self.assertEqual(fresh.fields["replay"].get(),
                             str(self.rofl))
            self.assertEqual(fresh.replay_flow.rofl_path,
                             str(self.rofl))
            self.assertEqual(fresh.replay_flow.players, [])
            self._wait_dor()
        self.assertEqual(fresh.dor_flow.selected.riot_id, "Aki#001")
        self.assertFalse(fresh.dor_flow.is_checked(3))
        self.assertFalse(fresh.combined_state.verified)
        self.assertIn("確認", fresh.combined_status.get())


if __name__ == "__main__":
    unittest.main()
