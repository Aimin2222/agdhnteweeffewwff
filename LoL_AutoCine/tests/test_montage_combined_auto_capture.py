"""Tests for combined step 2: capture おまかせ (auto) + preview display.

Synthetic fixtures only (no real player names).  Run from the
staging root:
    xvfb-run -a python3 tests/test_montage_combined_auto_capture.py
"""
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from montage_studio import combined_flow, live_capture
from montage_studio.combined_flow import CombinedState
from montage_studio.live_capture import (
    capture_selection, capture_shots, validate_capture_options)
from montage_studio.planner import PlanError
from montage_studio.preview import timeline_model


def hand_plan():
    """Three shots: filmable / no cutaway range / proposal HOLD."""
    def shot(sid, start, length, event_offset):
        return {"shot_id": sid,
                "source_start": start, "source_end": start + length,
                "output_start": start, "output_end": start + length,
                "anchor_event": sid, "anchor_output": start + event_offset,
                "events": [{"id": sid, "role": "kill",
                            "match_time": (start + event_offset) / 60,
                            "source_frame": start + event_offset,
                            "output_frame": start + event_offset}],
                "camera": {"status": "PLANNED_NOT_CAPTURED"},
                "grade": 0.3}
    shots = [shot("shot-001", 0, 180, 90),      # cutaway ranges exist
             shot("shot-002", 180, 30, 15),     # protected zone covers all
             shot("shot-003", 210, 180, 90)]    # HOLD below
    return {"schema": "AC_MONTAGE_PLAN_V1", "fps": 60,
            "duration_frames": 390,
            "beat_frames": [90, 195, 300],
            "shots": shots,
            "music_analysis": {"start_seconds": 0},
            "capture_handoff": {
                "sync_anchors": {"match0": 0.0, "video0": 0.0,
                                 "match1": 10.0, "video1": 10.0},
                "shots": [
                    {"shot_id": "shot-001",
                     "status": "WAIT_LIVE_EVIDENCE", "reason": None},
                    {"shot_id": "shot-002",
                     "status": "WAIT_LIVE_EVIDENCE", "reason": None},
                    {"shot_id": "shot-003",
                     "status": "HOLD_CAPTURE_PROPOSAL",
                     "reason": "合成HOLD理由"}]}}


OPTS = {"scope": "auto", "confirmed_same_replay": True,
        "confirmed_exclusive": True, "approved": {"BLUE": ["third"]}}


class SelectionTests(unittest.TestCase):
    def test_auto_films_only_filmable_and_records_reasons(self):
        rows = capture_selection(hand_plan(), "auto")
        self.assertEqual([r["selected"] for r in rows],
                         [True, False, False])
        self.assertIsNone(rows[0]["reason"])
        self.assertIn("切替区間なし", rows[1]["reason"])
        self.assertIn("合成HOLD理由", rows[2]["reason"])
        self.assertTrue(rows[0]["cutaway_ranges"])

    def test_first_and_all_selection_unchanged(self):
        first = capture_selection(hand_plan(), "first")
        self.assertEqual([r["selected"] for r in first],
                         [True, False, False])
        self.assertIn("切替区間なし", first[1]["reason"])
        every = capture_selection(hand_plan(), "all")
        self.assertEqual([r["selected"] for r in every],
                         [True, True, True])
        self.assertEqual([r["filmable"] for r in every],
                         [True, False, False])
        off = capture_selection(hand_plan(), "off")
        self.assertFalse(any(r["selected"] for r in off))

    def test_validate_capture_options_accepts_auto(self):
        self.assertEqual(validate_capture_options(OPTS)["scope"], "auto")
        with self.assertRaises(PlanError):
            validate_capture_options(dict(OPTS, scope="sometimes"))

    def test_combined_gate_accepts_auto_only_when_verified(self):
        state = CombinedState()
        with self.assertRaisesRegex(PlanError, "同じ試合の確認"):
            state.ensure_capture_allowed("auto", None, None)
        with self.assertRaisesRegex(PlanError, "auto"):
            state.ensure_capture_allowed("scan", None, None)
        state.report = SimpleNamespace(ok=True)
        state.export_path = "synthetic.combined-events.json"
        state.fingerprint = "synthetic-fingerprint"
        with patch.object(combined_flow, "combined_fingerprint",
                          return_value="synthetic-fingerprint"):
            state.ensure_capture_allowed("auto", None, None)
            state.ensure_capture_allowed("first", None, None)
            state.ensure_capture_allowed("all", None, None)
            with self.assertRaises(PlanError):
                state.ensure_capture_allowed("off", None, None)


class CaptureShotsAutoTests(unittest.TestCase):
    def _project(self, root):
        replay = root / "match.rofl"
        replay.write_bytes(b"synthetic")
        return {"replay": str(replay), "events_json": "",
                "player_aliases": ["PlayerA"]}

    def test_auto_with_nothing_filmable_stops_without_fallback(self):
        plan = hand_plan()
        for row in plan["capture_handoff"]["shots"]:
            row["status"] = "HOLD_CAPTURE_PROPOSAL"
            row["reason"] = "合成HOLD理由"
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(live_capture, "draft_handoff",
                              lambda p, s, r: p["capture_handoff"]):
                with self.assertRaisesRegex(
                        PlanError, "録画だけの制作へは自動で切り替えません"):
                    capture_shots(self._project(root), plan, OPTS,
                                  root, "ffmpeg", "ffprobe",
                                  progress=log.append)
        # Reasons are in the log and on the plan (manifest source).
        self.assertEqual(len([m for m in log if "録画映像のまま" in m]), 3)
        selection = plan["capture_selection"]
        self.assertEqual(selection["scope"], "auto")
        self.assertTrue(all(r["reason"] for r in selection["shots"]))

    def test_all_still_stops_when_a_shot_cannot_be_filmed(self):
        plan = hand_plan()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            with patch.object(live_capture, "draft_handoff",
                              lambda p, s, r: p["capture_handoff"]):
                with self.assertRaisesRegex(PlanError, "HOLD"):
                    capture_shots(self._project(root), plan,
                                  dict(OPTS, scope="all"),
                                  root, "ffmpeg", "ffprobe")


class TimelineCaptureTests(unittest.TestCase):
    def test_auto_ranges_reasons_and_summary(self):
        model = timeline_model(hand_plan(), capture_scope="auto")
        self.assertEqual(model["capture_scope"], "auto")
        self.assertIn("3D撮影予定 1/3ショット", model["capture_summary"])
        first, second, third = model["shots"]
        self.assertTrue(first["capture_planned"])
        self.assertTrue(first["capture_ranges"])
        # The protected kill moment (frame 90) is never a capture range.
        for start, end in first["capture_ranges"]:
            self.assertFalse(start <= 90 < end)
        self.assertFalse(second["capture_planned"])
        self.assertIn("切替区間なし", second["capture_reason"])
        self.assertEqual(second["capture_ranges"], [])
        self.assertIn("合成HOLD理由", third["capture_reason"])

    def test_default_preview_shows_no_capture(self):
        model = timeline_model(hand_plan())
        self.assertEqual(model["capture_scope"], "off")
        self.assertFalse(any(b["capture_planned"]
                             for b in model["shots"]))

    def test_replay_only_all_marks_whole_shot(self):
        plan = hand_plan()
        plan["input_mode"] = "replay_only"
        model = timeline_model(plan, capture_scope="all")
        first = model["shots"][0]
        self.assertEqual(first["capture_ranges"], [[0, 180]])


def _has_display():
    try:
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_has_display(), "no display (run under xvfb-run)")
class DesktopAutoTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio import desktop
        from montage_studio.desktop import Studio

        self.desktop = desktop
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.studio = Studio(self.root,
                             projects_dir=str(self.dir / "projects"))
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

    def test_preview_capture_scope_mirrors_production(self):
        studio = self.studio
        studio.material_source.set("combined")
        self.assertEqual(
            studio._preview_capture_scope({"input_mode": "both"}), "auto")
        studio.material_source.set("replay")
        self.assertEqual(
            studio._preview_capture_scope(
                {"input_mode": "replay_only"}), "all")
        self.assertEqual(
            studio._preview_capture_scope(
                {"input_mode": "recording_only"}), "off")
        studio.edit_mode.set("detailed")
        studio.capture_scope.set("auto")
        self.assertEqual(
            studio._preview_capture_scope({"input_mode": "both"}), "auto")
        studio.capture_scope.set("first")
        self.assertEqual(
            studio._preview_capture_scope({"input_mode": "both"}), "first")

    def test_timeline_draws_green_capture_ranges(self):
        studio = self.studio
        model = timeline_model(hand_plan(), capture_scope="auto")
        studio.preview_timeline = model
        studio.open_preview_window()
        self.root.update_idletasks()
        fills = [studio._preview_canvas.itemcget(item, "fill")
                 for item in studio._preview_canvas.find_all()
                 if studio._preview_canvas.type(item) == "rectangle"]
        self.assertIn("#8fd18b", fills)

    def test_simple_combined_production_uses_auto(self):
        # Reuse the step-1 combined desktop fixtures (synthetic names).
        import time
        from test_montage_combined_desktop import (
            RECORDING_NAME, clip_events, replay_players, scan_result,
            total_events)

        studio = self.studio
        recording = self.dir / RECORDING_NAME
        recording.write_bytes(b"synthetic")
        rofl = self.dir / "match.rofl"
        rofl.write_bytes(b"synthetic")
        music = self.dir / "song.wav"
        music.write_bytes(b"synthetic")
        (self.dir / "TotalEvents.json").write_text(
            json.dumps(total_events()), encoding="utf-8")
        (self.dir / "ClipEvents.json").write_text(
            json.dumps(clip_events()), encoding="utf-8")

        studio.material_source.set("combined")
        studio._on_material_source_changed()
        studio._start_dor_load(recording, self.dir / "TotalEvents.json",
                               self.dir / "ClipEvents.json",
                               duration=611.0)
        deadline = time.time() + 5
        while time.time() < deadline:
            self.root.update()
            studio.poll()
            if studio.dor_flow.export is not None:
                break
            time.sleep(0.02)
        self.assertIsNotNone(studio.dor_flow.export)
        studio.replay_flow.load_rofl(rofl)
        studio.fields["replay"].set(str(rofl))
        studio.replay_flow.set_players(replay_players())
        studio._simple_player_list.delete(0, "end")
        for player in studio.replay_flow.players:
            studio._simple_player_list.insert("end", player.label())
        studio._after_replay_players()
        studio.replay_flow.scan_result = scan_result()
        self.root.update_idletasks()
        studio.start_combined_verify()
        self.assertTrue(studio.combined_state.verified)

        captured = {}

        def fake_produce(project, output, **kwargs):
            captured.update(kwargs)
            captured["project"] = project
            return {}

        studio.fields["music"].set(str(music))
        studio.fields["output"].set(str(self.dir / "out.mp4"))
        with patch.object(self.desktop, "produce", fake_produce):
            studio._launch = lambda job: job(studio.stop,
                                             lambda s: None)
            studio.start()
        self.assertEqual(captured["capture"]["scope"], "auto")


if __name__ == "__main__":
    unittest.main()
