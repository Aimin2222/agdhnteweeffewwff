"""Tests for the measured same-match fix (2026-12-11 PC measurement).

Real same-match pair measured by central: 21 kills, order/killer/
victim all equal, scan-dor time diff -0.016..+0.178s (median
+0.064s), assist sets equal, but event-id spaces differ (dor
sequential, scan API EventIDs).  Pairing by event_id shifted every
kill by one and falsely reported a 97s median diff.  These tests
reproduce that pattern with synthetic data only.

Also covers: replay-not-loaded guidance, scan reuse on repeated
verify, and main-window wheel scrolling (nested scrollers keep
priority until their edge, then the main canvas scrolls).

Run from the staging root:
    xvfb-run -a python3 tests/test_montage_combined_measured_fix.py
"""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import desktop
from montage_studio.combined_flow import compare_events

NAMES = ["Aki", "Ben", "Cho", "Dan", "Eli",
         "Fay", "Gil", "Hal", "Ivy", "Jay"]
ORDER = {"Aki#001": "Ahri", "Ben#002": "Brand", "Cho#003": "Corki",
         "Dan#004": "Darius", "Eli#005": "Ezreal"}
CHAOS = {"Fay#006": "Fiora", "Gil#007": "Garen", "Hal#008": "Hecarim",
         "Ivy#009": "Irelia", "Jay#010": "Jax"}
RECORDING_NAME = "2026-01-01 10-00-00.mp4"
DURATION = 611.0


def measured_pair():
    """21 kills in the measured pattern (synthetic participants)."""
    diffs = [-0.016] + [0.064] * 19 + [0.178]
    dor, scan = [], []
    scan_id = 2
    for i in range(21):
        killer = NAMES[i % 10]
        victim = NAMES[(i + 5) % 10]
        assisters = [NAMES[(i + 1) % 10]] if i % 3 else []
        t = 100.0 + i * 40.0
        dor.append({"event_id": i + 1, "time": t, "killer": killer,
                    "victim": victim, "assisters": list(assisters)})
        scan.append({"event_id": scan_id, "time": t + diffs[i],
                     "killer": killer, "victim": victim,
                     "assisters": list(assisters)})
        scan_id += 1 + (i % 2)  # API ids also count non-kill events
    return dor, scan


def small_pair(scan_ids=(2, 5, 7), diffs=(0.1, 0.064, -0.018)):
    dor = [
        {"event_id": 1, "time": 100.0, "killer": "Ben",
         "victim": "Fay", "assisters": ["Aki"]},
        {"event_id": 2, "time": 200.0, "killer": "Aki",
         "victim": "Fay", "assisters": ["Ben"]},
        {"event_id": 3, "time": 205.0, "killer": "Aki",
         "victim": "Gil", "assisters": []},
    ]
    scan = [dict(row, event_id=scan_ids[i],
                 time=row["time"] + diffs[i],
                 assisters=list(row["assisters"]))
            for i, row in enumerate(dor)]
    return dor, scan


class MeasuredCompareTests(unittest.TestCase):
    def test_measured_pattern_same_match_scan_canonical(self):
        dor, scan = measured_pair()
        report = compare_events(dor, scan, dor_game_end=961.9,
                                full_clip_end=964.2, scan_length=967.9)
        self.assertEqual(report.canonical, "scan")
        self.assertTrue(report.minor)
        self.assertFalse(report.exact)
        self.assertEqual(report.mismatches, [])
        self.assertEqual(report.assist_diff_ids, [])
        self.assertAlmostEqual(report.max_time_diff, 0.178)
        self.assertAlmostEqual(report.median_time_diff, 0.064)
        self.assertNotIn("イベントID", report.summary())

    def test_id_space_diff_only_is_not_a_mismatch(self):
        dor, scan = small_pair(diffs=(0.0, 0.0, 0.0))
        report = compare_events(dor, scan)
        # Not dor-canonical: match_scan needs scan ids at filming.
        self.assertEqual(report.canonical, "scan")
        self.assertEqual(report.mismatches, [])

    def test_exact_including_ids_stays_dor_canonical(self):
        dor, _scan = small_pair()
        report = compare_events(dor, [dict(r) for r in dor])
        self.assertTrue(report.exact)
        self.assertEqual(report.canonical, "dor")

    def test_half_second_boundary_passes_over_stops(self):
        dor, scan = small_pair(diffs=(0.5, 0.0, 0.0))
        self.assertEqual(compare_events(dor, scan).canonical, "scan")
        dor, scan = small_pair(diffs=(0.51, 0.0, 0.0))
        report = compare_events(dor, scan)
        self.assertIsNone(report.canonical)
        self.assertIn("時刻差が大きい", report.summary())

    def test_assist_diff_only_scan_canonical(self):
        dor, scan = measured_pair()
        self.assertTrue(dor[4]["assisters"])
        scan[4]["assisters"] = []
        report = compare_events(dor, scan)
        self.assertEqual(report.canonical, "scan")
        self.assertEqual(report.assist_diff_ids, [5])

    def test_killer_mismatch_stops_without_id_noise(self):
        dor, scan = measured_pair()
        scan[4]["killer"] = "Jay" if scan[4]["killer"] != "Jay" else "Aki"
        report = compare_events(dor, scan)
        self.assertIsNone(report.canonical)
        self.assertTrue(any("5件目のキラーが違います" in m
                            for m in report.mismatches))
        self.assertFalse(any("イベントID" in m
                             for m in report.mismatches))

    def test_count_and_order_mismatch_stop(self):
        dor, scan = measured_pair()
        # A subset (20 of 21, all matching) is accepted as the same
        # match; the fuller side becomes canonical.
        self.assertEqual(compare_events(dor, scan[:20]).canonical, "dor")
        swapped = list(scan)
        swapped[0], swapped[1] = swapped[1], swapped[0]
        self.assertIsNone(compare_events(dor, swapped).canonical)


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


def measured_scan_result():
    _dor, scan = measured_pair()
    _d, rows = small_pair()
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
class MeasuredDesktopTests(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from montage_studio.desktop import Studio

        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.recording = self.dir / RECORDING_NAME
        self.recording.write_bytes(b"synthetic")
        self.rofl = self.dir / "match.rofl"
        self.rofl.write_bytes(b"synthetic")
        (self.dir / "TotalEvents.json").write_text(
            json.dumps(total_events()), encoding="utf-8")
        (self.dir / "ClipEvents.json").write_text(
            json.dumps(clip_events()), encoding="utf-8")
        self.root = tk.Tk()
        self.root.geometry("900x500")
        self.studio = Studio(self.root,
                             projects_dir=str(self.dir / "projects"))
        self.root.update_idletasks()
        self.root.update()
        self.warnings = []
        for name, fake in (
                ("showwarning",
                 lambda t, m, **k: self.warnings.append((t, m))),
                ("askyesno", lambda t, m, **k: True)):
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

    def _load_replay_side(self, scan=None):
        studio = self.studio
        studio.replay_flow.load_rofl(self.rofl)
        studio.fields["replay"].set(str(self.rofl))
        studio.replay_flow.set_players(replay_players())
        studio._simple_player_list.delete(0, "end")
        for player in studio.replay_flow.players:
            studio._simple_player_list.insert("end", player.label())
        studio._after_replay_players()
        if scan is not None:
            studio.replay_flow.scan_result = scan
        self.root.update_idletasks()

    def _log_text(self):
        return self.studio.log.get("1.0", "end")

    def test_dor_first_shows_guidance_not_roster_mismatch(self):
        self._switch("combined")
        self._load_dor()
        status = self.studio.combined_status.get()
        self.assertIn("リプレイ（ROFL）も読み込んでください", status)
        self.assertNotIn("選手照合不一致", status)

    def test_measured_verify_ok_and_scan_reused(self):
        self._switch("combined")
        self._load_dor()
        self._load_replay_side(scan=measured_scan_result())
        studio = self.studio
        self.assertIn("選手10人一致", studio.combined_status.get())
        studio.start_combined_verify()
        self.assertTrue(studio.combined_state.verified)
        self.assertEqual(studio.combined_state.report.canonical, "scan")
        self.assertIn("OK", studio.combined_status.get())
        # Combined export carries scan ids for strict match_scan.
        data = json.loads(Path(
            studio.fields["events_json"].get()).read_text(
                encoding="utf-8"))
        self.assertEqual([e["event_id"] for e in data["events"]],
                         [2, 5, 7])
        self.assertEqual(data["canonical_events"], "scan")
        # Cached scan was reused, not re-scanned at 8x.
        self.assertIn("再利用しました", self._log_text())
        self.assertNotIn("スキャンが完了しました", self._log_text())
        # Repeated verify reuses again and stays verified.
        studio.start_combined_verify()
        self.assertTrue(studio.combined_state.verified)
        self.assertEqual(self._log_text().count("再利用しました"), 2)
        self.assertNotIn("スキャンが完了しました", self._log_text())

    def test_rofl_change_discards_scan_cache(self):
        self._switch("combined")
        self._load_dor()
        self._load_replay_side(scan=measured_scan_result())
        self.assertIsNotNone(self.studio.replay_flow.scan_result)
        other = self.dir / "other.rofl"
        other.write_bytes(b"synthetic")
        self.studio.replay_flow.load_rofl(other)
        self.assertIsNone(self.studio.replay_flow.scan_result)

    # -- wheel scrolling ----------------------------------------------

    def _wheel(self, widget, delta):
        self.studio._on_main_mousewheel(
            SimpleNamespace(widget=widget, delta=delta, num=None))
        self.root.update_idletasks()

    def _canvas_first(self):
        return self.studio._main_scroll_canvas.yview()[0]

    def _reset_canvas(self):
        self.studio._main_scroll_canvas.yview_moveto(0)
        self.root.update_idletasks()
        self.assertEqual(self._canvas_first(), 0.0)

    def test_wheel_over_plain_widgets_scrolls_main(self):
        import tkinter as tk
        from tkinter import ttk
        canvas = self.studio._main_scroll_canvas
        self.assertLess(canvas.yview()[1], 1.0)  # content scrollable
        frame = ttk.Frame(self.root)
        frame.pack()
        label = ttk.Label(frame, text="x")
        label.pack()
        button = ttk.Button(frame, text="x")
        button.pack()
        scale = ttk.Scale(frame, from_=0, to=1, orient="horizontal")
        scale.pack()
        self.root.update_idletasks()
        for widget in (label, button, frame, scale,
                       self.studio._main_content, canvas,
                       self.studio.log.master):
            self._reset_canvas()
            self._wheel(widget, -120)
            self.assertGreater(self._canvas_first(), 0.0,
                               widget.winfo_class())

    def test_wheel_nested_scroller_priority_then_edge(self):
        import tkinter as tk
        lb = tk.Listbox(self.root, height=3)
        for i in range(30):
            lb.insert("end", str(i))
        lb.pack()
        short = tk.Listbox(self.root, height=8)
        short.insert("end", "only")
        short.pack()
        self.root.update_idletasks()
        self.root.update()
        # Long list at top, wheel down: list keeps priority.
        self._reset_canvas()
        self._wheel(lb, -120)
        self.assertEqual(self._canvas_first(), 0.0)
        # Long list at bottom, wheel down: main takes over.
        lb.yview_moveto(1.0)
        self.root.update_idletasks()
        self._wheel(lb, -120)
        self.assertGreater(self._canvas_first(), 0.0)
        # Long list at bottom, wheel up: list keeps priority.
        self._reset_canvas()
        self._wheel(lb, 120)
        self.assertEqual(self._canvas_first(), 0.0)
        # Short list cannot scroll: main scrolls both ways.
        self._wheel(short, -120)
        self.assertGreater(self._canvas_first(), 0.0)

    def test_wheel_log_and_combobox_edges(self):
        from tkinter import ttk
        log = self.studio.log
        log.configure(state="normal")
        log.delete("1.0", "end")
        log.insert("1.0", "\n".join(str(i) for i in range(50)))
        log.configure(state="disabled")
        combo = ttk.Combobox(self.root, values=("a", "b", "c"),
                             state="readonly")
        combo.pack()
        self.root.update_idletasks()
        self.root.update()
        # Log at top, wheel down: log priority.
        log.yview_moveto(0)
        self._reset_canvas()
        self._wheel(log, -120)
        self.assertEqual(self._canvas_first(), 0.0)
        # Log at bottom, wheel down: main takes over.
        log.yview_moveto(1.0)
        self.root.update_idletasks()
        self._wheel(log, -120)
        self.assertGreater(self._canvas_first(), 0.0)
        # Combobox middle: widget priority both ways.
        combo.current(1)
        self._reset_canvas()
        self._wheel(combo, -120)
        self.assertEqual(self._canvas_first(), 0.0)
        self._wheel(combo, 120)
        self.assertEqual(self._canvas_first(), 0.0)
        # Combobox at last value, wheel down: main takes over.
        combo.current(2)
        self._wheel(combo, -120)
        self.assertGreater(self._canvas_first(), 0.0)
        # Combobox at first value, wheel up: main takes over.
        combo.current(0)
        self.studio._main_scroll_canvas.yview_moveto(0.5)
        self.root.update_idletasks()
        before = self._canvas_first()
        self._wheel(combo, 120)
        self.assertLess(self._canvas_first(), before)

    def test_wheel_other_window_and_main_scrollbar_ignored(self):
        import tkinter as tk
        from tkinter import ttk
        win = tk.Toplevel(self.root)
        label = ttk.Label(win, text="preview")
        label.pack()
        self.root.update_idletasks()
        self._reset_canvas()
        self._wheel(label, -120)
        self.assertEqual(self._canvas_first(), 0.0)
        win.destroy()
        # Main scrollbar: its class binding already scrolls canvas;
        # the handler must not scroll a second time.
        self._wheel(self.studio._main_scrollbar, -120)
        self.assertEqual(self._canvas_first(), 0.0)

    def test_wheel_tree_scrollbar_follows_tree_edge(self):
        from tkinter import ttk
        # Own tree+scrollbar: the studio manual tree sits in the
        # initially-closed advanced section, so its geometry (and
        # yview) is degenerate until opened.
        frame = ttk.Frame(self.root)
        frame.pack()
        tree = ttk.Treeview(frame, columns=("a",), show="headings",
                            height=3)
        scrollbar = ttk.Scrollbar(frame, orient="vertical",
                                  command=tree.yview)
        tree.configure(yscrollcommand=scrollbar.set)
        tree.pack(side="left")
        scrollbar.pack(side="right", fill="y")
        for i in range(30):
            tree.insert("", "end", values=(i,))
        self.root.update_idletasks()
        self.root.update()
        tree.yview_moveto(0)
        self._reset_canvas()
        self._wheel(scrollbar, -120)
        self.assertEqual(self._canvas_first(), 0.0)
        tree.yview_moveto(1.0)
        self.root.update_idletasks()
        self._wheel(scrollbar, -120)
        self.assertGreater(self._canvas_first(), 0.0)


if __name__ == "__main__":
    unittest.main()
