"""Tests for per-kill exclusion (kill-list checkbox unchecks a kill).

New test file for the kill-exclusion follow-up to replay integration.
Existing tests/test_montage_*.py files are NOT edited (test-file
policy, 2026-12-09).

The kill-list checkboxes in the simple UI now really exclude kills
from the plan (v1 only showed the checkbox state; the plan still
contained every kill). The exclusion is applied at the PLAN level:

* the scan export file (AC_MONTAGE_EVENT_EXPORT_V1) is NEVER filtered
  -- it stays the full match ChampionKill set, because the 3D filming
  identity check (live_capture.match_scan) needs the full set.
* ReplayFlow.excluded_event_ids() collects the unchecked event ids.
* The GUI passes them to produce()/prepare() as exclude_event_ids.
* planner.impacts() skips those event ids, so they never enter the
  plan. prepare() fails loudly when the exclusion leaves no kill.

Covers:
* impacts(): no exclusion / exclude one / exclude all / exclude a
  non-target kill (no effect) / manual kill (1,000,000+ id) /
  string id in the exclusion list / an excluded kill does not block
  the pair dedup for a later same-pair kill
* prepare(): recording_only manual kills (exclude one / exclude all
  -> PlanError with a clear message); "both" scanner kills
  (exclude one / exclude all -> PlanError / exclude non-target);
  no exclusion keeps the old behaviour
* ReplayFlow: checkbox state -> excluded_event_ids() (one unchecked /
  all checked / all unchecked / no scan or no target / 0-kill target);
  the assist toggle includes assists in the excludable list
* write_events_json(): the export file still contains the FULL match
  set even when a kill is unchecked (never filtered)
* draft preview: the preview prepare() path receives the same
  exclusion set as production start in simple mode, no exclusion in
  detailed mode, and an all-unchecked preview reports preview_failed

Run from this directory (the exclusion-step1 staging root):
    python3 tests/test_montage_kill_exclusion.py
    python3 -m unittest tests.test_montage_kill_exclusion -v
"""

import json
import queue
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.players import Player
from core.scanner import ScanResult
from montage_studio import media, project
from montage_studio.desktop import (
    Studio,
    kill_exclude_event_ids,
    prepare_preview_plan,
)
from montage_studio.planner import PlanError, Sync, impacts
from montage_studio.replay_flow import ReplayFlow, write_events_json

# Fake ffprobe output: a 120-second recording/music file with one video
# and one audio stream. The real media.duration / media.stream run on
# this dict; only media.tools / media.probe are monkeypatched.
FAKE_PROBE = {
    "streams": [
        {"codec_type": "video", "duration": "120"},
        {"codec_type": "audio", "duration": "120"},
    ],
    "format": {"duration": "120"},
}
# A beat every 0.5s across the 120-second music section.
BEATS_120 = [0.5 * i for i in range(240)]

# Identity sync over a 120s match (video time == match time).
SYNC_120 = Sync(0.0, 0.0, 120.0, 120.0)
FRAMES_120 = 120 * 60


def scanner_events():
    """Normalized scanner events for a 120s match (target: Aimin)."""
    return [
        {"event_id": 1, "time": 10.0, "killer": "Aimin",
         "victim": "Enemy1", "assisters": []},
        {"event_id": 2, "time": 30.0, "killer": "Aimin",
         "victim": "Enemy2", "assisters": []},
        {"event_id": 3, "time": 50.0, "killer": "Aimin",
         "victim": "Enemy3", "assisters": []},
        # Not the target's kill: no role, never in the plan.
        {"event_id": 4, "time": 70.0, "killer": "Enemy4",
         "victim": "Enemy5", "assisters": []},
        # The target's death (role "death").
        {"event_id": 5, "time": 90.0, "killer": "Enemy1",
         "victim": "Aimin", "assisters": []},
    ]


def target_player():
    return Player(0, "Aimin", "Aimin#JP1", "Aimin", "Jinx", "ORDER")


def replay_scan_events():
    """Normalized events for the ReplayFlow tests (target: Aimin).

    Mirrors the replay-integration fixture: the target's kills are
    1, 2, 3, 6; event 4 is the target's assist; event 5 is not the
    target's kill.
    """
    return [
        {"event_id": 1, "time": 10.0, "killer": "Aimin",
         "victim": "Enemy1", "assisters": []},
        {"event_id": 2, "time": 15.0, "killer": "Aimin",
         "victim": "Enemy2", "assisters": ["Player3"]},
        {"event_id": 3, "time": 22.0, "killer": "Aimin",
         "victim": "Enemy3", "assisters": []},
        {"event_id": 4, "time": 50.0, "killer": "Player2",
         "victim": "Enemy3", "assisters": ["Aimin"]},
        {"event_id": 5, "time": 70.0, "killer": "Enemy4",
         "victim": "Player3", "assisters": []},
        {"event_id": 6, "time": 90.0, "killer": "Aimin",
         "victim": "Enemy4", "assisters": []},
    ]


def scan_result_fixture(events=None, length=120.0, complete=True):
    events = list(events) if events is not None else scanner_events()
    return ScanResult(len(events), [], length, complete, events)


def replay_scan_result_fixture(events=None, length=120.0, complete=True):
    events = list(events) if events is not None else replay_scan_events()
    return ScanResult(len(events), [], length, complete, events)


def impact_ids(impacts_list):
    return [e.event_id for e in impacts_list]


class ImpactsExclusionTestCase(unittest.TestCase):
    """planner.impacts() with exclude_event_ids."""

    def test_no_exclusion_all_target_kills(self):
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120)
        # Kills 1, 2, 3 (role kill) and death 5 (role death) are the
        # target's events; the non-target kill 4 is skipped.
        self.assertEqual(impact_ids(got), ["1", "2", "3", "5"])
        self.assertEqual([e.role for e in got],
                         ["kill", "kill", "kill", "death"])

    def test_exclude_one_kill(self):
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=[2])
        self.assertEqual(impact_ids(got), ["1", "3", "5"])

    def test_exclude_all_target_kills_returns_empty(self):
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=[1, 2, 3, 5])
        self.assertEqual(got, [])

    def test_exclude_non_target_kill_no_effect(self):
        # Event 4 is not the target's kill (it never enters the plan),
        # so excluding it changes nothing.
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=[4])
        self.assertEqual(impact_ids(got), ["1", "2", "3", "5"])

    def test_exclude_manual_kill(self):
        # A manual add gets an int event_id from 1_000_000+ at merge
        # time; the exclusion must match it exactly like a scanner id.
        events = scanner_events() + [
            {"event_id": 1000000, "time": 40.0, "killer": "Aimin",
             "victim": "Enemy9", "assisters": [], "source": "manual"}]
        got = impacts(events, ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=[1000000])
        self.assertEqual(impact_ids(got), ["1", "2", "3", "5"])
        # Without the exclusion the manual kill is in the plan.
        got2 = impacts(events, ["Aimin"], SYNC_120, FRAMES_120)
        self.assertIn("1000000", impact_ids(got2))

    def test_exclude_by_string_id(self):
        # The GUI / ReplayFlow may hand the id over as a string; the
        # exclusion must still match the int event_id.
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=["2"])
        self.assertEqual(impact_ids(got), ["1", "3", "5"])

    def test_excluded_event_does_not_block_pair_dedup(self):
        # Same killer/victim pair within 1.5s: the second is normally
        # dropped as a duplicate of the first. When the first is
        # excluded, it must not suppress the second.
        events = [
            {"event_id": 10, "time": 20.0, "killer": "Aimin",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 11, "time": 21.0, "killer": "Aimin",
             "victim": "Enemy1", "assisters": []},
        ]
        without = impacts(events, ["Aimin"], SYNC_120, FRAMES_120)
        self.assertEqual(impact_ids(without), ["10"])
        with_excl = impacts(events, ["Aimin"], SYNC_120, FRAMES_120,
                            exclude_event_ids=[10])
        self.assertEqual(impact_ids(with_excl), ["11"])

    def test_exclude_death(self):
        got = impacts(scanner_events(), ["Aimin"], SYNC_120, FRAMES_120,
                      exclude_event_ids=[5])
        self.assertEqual(impact_ids(got), ["1", "2", "3"])
        self.assertNotIn("5", impact_ids(got))


class PrepareExclusionTestCase(unittest.TestCase):
    """project.prepare() with exclude_event_ids (mocked media)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write_manual(self, entries, name="manual.json"):
        path = self.root / name
        payload = {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1",
                   "events": entries}
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
        return path

    def _manual_kills(self, times):
        return self._write_manual([
            {"id": f"m{i + 1}", "action": "add", "time": t,
             "killer": "PlayerA", "victim": f"Enemy{i + 1}",
             "assisters": []}
            for i, t in enumerate(times)])

    def _recording_only_project(self, manual_path, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "player_aliases": ["PlayerA"],
                "input_mode": "recording_only",
                "music_start": 0,
                "beats": list(BEATS_120)}
        if manual_path is not None:
            proj["manual_events_json"] = str(manual_path)
        proj.update(overrides)
        return proj

    def _both_project(self, events_json, **overrides):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(events_json),
                "player_aliases": ["PlayerA"],
                "sync": {"match0": 0.0, "video0": 0.0,
                         "match1": 60.0, "video1": 60.0},
                "music_start": 0,
                "beats": list(BEATS_120)}
        proj.update(overrides)
        return proj

    @staticmethod
    def _shot_events(plan):
        out = {}
        for shot in plan["shots"]:
            for event in shot["events"]:
                out[event["id"]] = (event["match_time"],
                                    event["source_frame"])
        return out

    def test_recording_only_exclude_one_manual_kill(self):
        # Manual kills get event_ids 1000000, 1000001 (merge order).
        manual = self._manual_kills([20.0, 50.0])
        proj = self._recording_only_project(manual)
        (_v, _m, plan, _f, _fp, _s) = project.prepare(
            proj, progress=lambda s: None, exclude_event_ids=[1000000])
        shots = self._shot_events(plan)
        self.assertNotIn("1000000", shots)
        self.assertIn("1000001", shots)
        self.assertEqual(shots["1000001"], (50.0, 50.0 * 60))
        self.assertEqual(plan["source_event_count"], 1)
        # The excluded manual kill is reported as dropped, not applied.
        self.assertEqual(plan["manual_events_applied"], [1000001])
        self.assertEqual(
            [d["event_id"] for d in plan["manual_events_dropped"]],
            [1000000])

    def test_recording_only_exclude_all_manual_kills_fails_loudly(self):
        manual = self._manual_kills([20.0, 50.0])
        proj = self._recording_only_project(manual)
        with self.assertRaises(PlanError) as ctx:
            project.prepare(proj, progress=lambda s: None,
                            exclude_event_ids=[1000000, 1000001])
        self.assertIn("対象のキルが残りませんでした", str(ctx.exception))

    def test_recording_only_no_exclusion_unchanged(self):
        manual = self._manual_kills([20.0, 50.0])
        proj = self._recording_only_project(manual)
        (_v, _m, plan, _f, _fp, _s) = project.prepare(
            proj, progress=lambda s: None)
        shots = self._shot_events(plan)
        self.assertIn("1000000", shots)
        self.assertIn("1000001", shots)
        self.assertEqual(plan["source_event_count"], 2)

    def test_both_mode_exclude_one_scanner_kill(self):
        events_json = self.root / "events.json"
        events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 10.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "PlayerA",
             "victim": "Enemy2", "assisters": []}]}), encoding="utf-8")
        proj = self._both_project(events_json)
        (_v, _m, plan, _f, _fp, _s) = project.prepare(
            proj, progress=lambda s: None, exclude_event_ids=[1])
        shots = self._shot_events(plan)
        self.assertNotIn("1", shots)
        self.assertIn("2", shots)
        self.assertEqual(shots["2"], (30.0, 30.0 * 60))
        self.assertEqual(plan["source_event_count"], 1)

    def test_both_mode_exclude_all_scanner_kills_fails_loudly(self):
        events_json = self.root / "events.json"
        events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 10.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "PlayerA",
             "victim": "Enemy2", "assisters": []}]}), encoding="utf-8")
        proj = self._both_project(events_json)
        with self.assertRaises(PlanError) as ctx:
            project.prepare(proj, progress=lambda s: None,
                            exclude_event_ids=[1, 2])
        self.assertIn("対象のキルが残りませんでした", str(ctx.exception))

    def test_both_mode_exclude_non_target_kill_no_effect(self):
        # Event 3 is not the target's kill; excluding it changes
        # nothing about the target's plan.
        events_json = self.root / "events.json"
        events_json.write_text(json.dumps({"events": [
            {"event_id": 1, "time": 10.0, "killer": "PlayerA",
             "victim": "Enemy1", "assisters": []},
            {"event_id": 2, "time": 30.0, "killer": "PlayerA",
             "victim": "Enemy2", "assisters": []},
            {"event_id": 3, "time": 40.0, "killer": "Enemy9",
             "victim": "Enemy8", "assisters": []}]}), encoding="utf-8")
        proj = self._both_project(events_json)
        (_v, _m, plan, _f, _fp, _s) = project.prepare(
            proj, progress=lambda s: None, exclude_event_ids=[3])
        shots = self._shot_events(plan)
        self.assertIn("1", shots)
        self.assertIn("2", shots)
        self.assertEqual(plan["source_event_count"], 2)


class ReplayFlowExclusionTestCase(unittest.TestCase):
    """ReplayFlow checkbox state -> excluded_event_ids()."""

    def _flow_with_scan(self, player=None):
        flow = ReplayFlow()
        flow.load_rofl("/tmp/fake.rofl")
        flow.set_players([target_player()])
        flow.set_scan_result(replay_scan_result_fixture())
        flow.select_player(player if player is not None
                           else target_player())
        return flow

    def test_uncheck_one_kill(self):
        flow = self._flow_with_scan()
        # The target's kills are events 1, 2, 3, 6 (event 4 is an
        # assist of the target, event 5 is not the target's kill).
        self.assertEqual(flow.excluded_event_ids(), [])
        flow.set_checked(2, False)
        self.assertEqual(flow.excluded_event_ids(), [2])
        # The checked kills are the complement.
        self.assertEqual(
            [k.event_id for k in flow.checked_kills()], [1, 3, 6])

    def test_all_checked_nothing_excluded(self):
        flow = self._flow_with_scan()
        self.assertEqual(flow.excluded_event_ids(), [])

    def test_uncheck_all_kills(self):
        flow = self._flow_with_scan()
        for event_id in (1, 2, 3, 6):
            flow.set_checked(event_id, False)
        self.assertEqual(sorted(flow.excluded_event_ids()), [1, 2, 3, 6])
        self.assertEqual(flow.checked_kills(), [])

    def test_no_scan_or_no_target_empty(self):
        flow = ReplayFlow()
        self.assertEqual(flow.excluded_event_ids(), [])
        flow.load_rofl("/tmp/fake.rofl")
        self.assertEqual(flow.excluded_event_ids(), [])
        flow.set_players([target_player()])
        self.assertEqual(flow.excluded_event_ids(), [])

    def test_zero_kill_target_empty(self):
        # A target with no kills: filtered_kills() raises PlanError,
        # but excluded_event_ids() must not raise (the production
        # itself fails loudly in prepare() instead).
        flow = ReplayFlow()
        flow.load_rofl("/tmp/fake.rofl")
        flow.set_players([target_player()])
        no_kill = Player(5, "Enemy1", "Enemy1#JP1", "Enemy1",
                         "Yasuo", "CHAOS")
        flow.set_scan_result(scan_result_fixture(events=[
            {"event_id": 1, "time": 10.0, "killer": "Aimin",
             "victim": "Enemy1", "assisters": []}]))
        flow.select_player(no_kill)
        self.assertEqual(flow.excluded_event_ids(), [])

    def test_include_assists_toggle(self):
        # Event 4 is the target's assist (Player2 kills, Aimin
        # assists). With assists included it is excludable; without
        # it, it is not in the kill list at all.
        flow = self._flow_with_scan()
        self.assertNotIn(4, [k.event_id for k in flow.filtered_kills()])
        flow.set_include_assists(True)
        self.assertIn(4, [k.event_id for k in flow.filtered_kills()])
        flow.set_checked(4, False)
        self.assertEqual(flow.excluded_event_ids(), [4])
        flow.set_checked(4, True)
        self.assertEqual(flow.excluded_event_ids(), [])


class ExportNotFilteredTestCase(unittest.TestCase):
    """write_events_json() keeps the FULL match set (never filtered)."""

    def test_export_contains_all_events_including_unchecked(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        flow = ReplayFlow()
        flow.load_rofl("/tmp/fake.rofl")
        flow.set_players([target_player()])
        flow.set_scan_result(replay_scan_result_fixture())
        flow.select_player(target_player())
        flow.set_checked(2, False)
        # The unchecked kill is excluded from the plan, but the
        # export file must still contain every scanned event.
        self.assertEqual(flow.excluded_event_ids(), [2])
        dest = Path(tmp.name) / "scan-events.json"
        written = write_events_json(flow.scan_result, dest)
        data = json.loads(written.read_text(encoding="utf-8"))
        self.assertEqual(data["schema"], "AC_MONTAGE_EVENT_EXPORT_V1")
        self.assertEqual(
            sorted(e["event_id"] for e in data["events"]),
            [1, 2, 3, 4, 5, 6])
        self.assertTrue(data["complete"])


class PreviewExclusionTestCase(unittest.TestCase):
    """Draft-preview prepare() path receives the kill exclusion set."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps({"events": scanner_events()[:3]}),
            encoding="utf-8")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _project(self):
        return {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["Aimin"],
                "sync": {"match0": 0.0, "video0": 0.0,
                         "match1": 60.0, "video1": 60.0},
                "music_start": 0,
                "beats": list(BEATS_120)}

    @staticmethod
    def _flow_with_unchecked(*event_ids):
        flow = ReplayFlow()
        flow.load_rofl("/tmp/fake.rofl")
        flow.set_players([target_player()])
        flow.set_scan_result(replay_scan_result_fixture())
        flow.select_player(target_player())
        for event_id in event_ids:
            flow.set_checked(event_id, False)
        return flow

    @staticmethod
    def _shot_event_ids(plan):
        return [event["id"] for shot in plan["shots"]
                for event in shot["events"]]

    def test_simple_preview_plan_excludes_unchecked_kill(self):
        flow = self._flow_with_unchecked(2)
        excluded = kill_exclude_event_ids(flow, simple_mode=True)
        self.assertEqual(excluded, [2])

        (_v, _m, plan, _f, _fp, _s) = prepare_preview_plan(
            self._project(), excluded)

        self.assertEqual(self._shot_event_ids(plan), ["1", "3"])
        self.assertEqual(plan["source_event_count"], 2)

    def test_detailed_preview_plan_has_no_exclusion(self):
        flow = self._flow_with_unchecked(2)
        excluded = kill_exclude_event_ids(flow, simple_mode=False)
        self.assertEqual(excluded, [])

        (_v, _m, plan, _f, _fp, _s) = prepare_preview_plan(
            self._project(), excluded)

        self.assertEqual(self._shot_event_ids(plan), ["1", "2", "3"])
        self.assertEqual(plan["source_event_count"], 3)

    def test_simple_preview_all_unchecked_fails_loudly(self):
        flow = self._flow_with_unchecked(1, 2, 3)
        excluded = kill_exclude_event_ids(flow, simple_mode=True)
        self.assertEqual(sorted(excluded), [1, 2, 3])

        with self.assertRaises(PlanError) as ctx:
            prepare_preview_plan(self._project(), excluded)
        self.assertIn("対象のキルが残りませんでした", str(ctx.exception))

    def test_preview_worker_reports_all_unchecked_as_preview_failed(self):
        # Studio.__new__ avoids tkinter: _preview_worker only needs the
        # message queue before prepare() raises. poll() turns this tag
        # into the visible preview failure status.
        studio = Studio.__new__(Studio)
        studio.messages = queue.Queue()

        studio._preview_worker(self._project(), [1, 2, 3])

        queued = []
        while not studio.messages.empty():
            queued.append(studio.messages.get_nowait())
        failures = [message for tag, message in queued
                    if tag == "preview_failed"]
        self.assertEqual(len(failures), 1)
        self.assertIn("対象のキルが残りませんでした", failures[0])


if __name__ == "__main__":
    unittest.main()
