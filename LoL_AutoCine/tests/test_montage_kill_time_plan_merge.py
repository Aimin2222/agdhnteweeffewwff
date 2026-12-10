"""Tests for kill-time manual add/edit, step 5 (merge into planning).

New test file for DESIGN_KILL_TIME_EDIT.md section 4. Existing
tests/test_montage_*.py files and the step-2/3/4 test files are NOT
edited (test-file policy, 2026-12-09).

Covers project.prepare() with the real project.py / planner.py / Sync:
the manual-events file is merged right after scan_rows(...) and right
before impacts(...), with no change to the argument shapes of impacts()
or make_plan(). The media layer is faked (monkeypatched media.tools /
media.probe; real media.local_file on empty temp files; supplied beat
map instead of real audio decode), so prepare() runs end-to-end on this
VM without a real recording, real music, or a real LoL replay:

* a manual add appears in the plan (its kill is a shot event)
* prepare() without manual_events_json behaves exactly as before
* a manual edit changes the plan time; deleting the edit reverts it
* a missing or corrupt manual file fails loudly (PlanError), so manual
  kills never silently vanish from the plan
* an out-of-range manual event is warned about and dropped, with the
  reason recorded in the plan (it never blocks the whole production)
* a manual add with no matching player alias is warned and dropped
* events_json is never rewritten; notes never reach the planner
* duplicate time against a scanner event / unknown edit target / stale
  edit are rejected with a clear reason
* the manual "source" marker does not survive into the plan

What is NOT run here (needs Aimin's PC, batched later): a real
recording + real music + real ROFL through prepare(), the Studio GUI
(tkinter), and the existing 55 montage tests on the PC runner.

Run from this directory (the killtime-step5 staging root):
    python3 tests/test_montage_kill_time_plan_merge.py
    python3 -m unittest discover -s tests -v
"""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, project
from montage_studio.planner import PlanError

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
BEATS = [0.5 * i for i in range(240)]

SCANNER_EVENTS = [
    {"event_id": 1, "time": 10.0, "killer": "PlayerA",
     "victim": "Enemy1", "assisters": []},
    {"event_id": 2, "time": 30.0, "killer": "Enemy2",
     "victim": "PlayerA", "assisters": []},
]


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class PlanMergeTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.recording = self.root / "game.mp4"
        self.music = self.root / "bgm.mp3"
        self.recording.write_bytes(b"")
        self.music.write_bytes(b"")
        self.events_json = self.root / "events.json"
        self.events_json.write_text(
            json.dumps({"events": SCANNER_EVENTS}), encoding="utf-8")
        self._tools = patch.object(
            media, "tools", return_value=("ffmpeg", "ffprobe"))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write_manual(self, entries, notes=None, name="manual.json"):
        path = self.root / name
        payload = {"schema": "AC_MONTAGE_MANUAL_EVENTS_V1",
                   "events": entries}
        if notes:
            payload["notes"] = notes
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
        return path

    def _base_project(self, manual_path=None):
        proj = {"schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(self.recording),
                "music": str(self.music),
                "events_json": str(self.events_json),
                "player_aliases": ["PlayerA"],
                "sync": {"match0": 0.0, "video0": 0.0,
                         "match1": 60.0, "video1": 60.0},
                "music_start": 0,
                "beats": list(BEATS)}
        if manual_path is not None:
            proj["manual_events_json"] = str(manual_path)
        return proj

    def _prepare(self, proj):
        messages = []
        result = project.prepare(proj, progress=messages.append)
        return result, messages

    @staticmethod
    def _shot_events(plan):
        """{event id (str): match_time} over all shots in the plan."""
        out = {}
        for shot in plan["shots"]:
            for event in shot["events"]:
                out[event["id"]] = event["match_time"]
        return out

    def test_manual_add_appears_in_plan(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        (video, music, plan, _ffmpeg, _ffprobe, _start), _msgs = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        self.assertIn("1000000", shots)
        self.assertEqual(shots["1000000"], 20.0)
        self.assertIn("1", shots)
        self.assertEqual(plan["source_event_count"], 3)
        self.assertEqual(plan["excluded_death_ids"], ["2"])
        self.assertEqual(plan["manual_events_applied"], [1000000])
        self.assertEqual(plan["manual_events_dropped"], [])
        # The manual "source" marker does not survive into the plan.
        for shot in plan["shots"]:
            for event in shot["events"]:
                self.assertNotIn("source", event)

    def test_no_manual_file_behaves_as_before(self):
        (video, music, plan, _ffmpeg, _ffprobe, _start), _msgs = \
            self._prepare(self._base_project())
        shots = self._shot_events(plan)
        self.assertEqual(shots, {"1": 10.0})
        self.assertEqual(plan["source_event_count"], 2)
        self.assertEqual(plan["excluded_death_ids"], ["2"])
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(plan["manual_events_dropped"], [])

    def test_manual_edit_changes_plan_time(self):
        manual = self._write_manual([
            {"id": "m2", "action": "edit", "event_id": 1, "time": 12.0}])
        (video, music, plan, _ffmpeg, _ffprobe, _start), _msgs = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        self.assertEqual(shots.get("1"), 12.0)
        self.assertEqual(plan["manual_events_applied"], [1])
        self.assertEqual(plan["manual_events_dropped"], [])
        # The merge filled original_time from the scanner event.
        merged, _rows = project._merge_manual_events(
            self._base_project(manual), list(SCANNER_EVENTS))
        edited = [r for r in merged if r.get("event_id") == 1][0]
        self.assertEqual(edited["source"], "manual_edit")
        self.assertEqual(edited["original_time"], 10.0)

    def test_delete_manual_edit_reverts_scanner_time(self):
        manual = self._write_manual([
            {"id": "m2", "action": "edit", "event_id": 1, "time": 12.0}])
        proj = self._base_project(manual)
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertEqual(self._shot_events(plan).get("1"), 12.0)
        # Simulate the GUI delete + save: the file now holds no entries.
        manual.write_text(
            json.dumps({"schema": "AC_MONTAGE_MANUAL_EVENTS_V1",
                        "events": []}), encoding="utf-8")
        (_v, _m, plan, _f, _fp, _s), _msgs = self._prepare(proj)
        self.assertEqual(self._shot_events(plan).get("1"), 10.0)
        self.assertEqual(plan["manual_events_applied"], [])

    def test_missing_manual_file_fails_loudly(self):
        before = _sha(self.events_json)
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(self.root / "nope.json"))
        self.assertIn("手動イベントファイルが読めません", str(ctx.exception))
        self.assertIn("nope.json", str(ctx.exception))
        self.assertEqual(_sha(self.events_json), before)

    def test_corrupt_manual_file_fails_loudly(self):
        bad = self.root / "bad.json"
        bad.write_text("not json{", encoding="utf-8")
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(bad))
        self.assertIn("手動イベントファイルが読めません", str(ctx.exception))
        wrong = self._write_manual([], name="wrong.json")
        wrong.write_text(
            json.dumps({"schema": "WRONG", "events": []}), encoding="utf-8")
        with self.assertRaises(PlanError):
            self._prepare(self._base_project(wrong))

    def test_out_of_range_manual_event_warned_and_dropped(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 70.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        (_v, _m, plan, _f, _fp, _s), messages = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        self.assertNotIn("1000000", shots)
        self.assertEqual(shots, {"1": 10.0})
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(plan["manual_events_dropped"], [
            {"event_id": 1000000, "time": 70.0,
             "reason": "outside_sync_anchors"}])
        warnings = [m for m in messages if "警告" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("70.0", warnings[0])
        self.assertIn("範囲外", warnings[0])

    def test_manual_add_with_no_matching_alias_warned_and_dropped(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 25.0,
             "killer": "EnemyX", "victim": "EnemyY", "assisters": []}])
        (_v, _m, plan, _f, _fp, _s), messages = \
            self._prepare(self._base_project(manual))
        self.assertNotIn("1000000", self._shot_events(plan))
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(plan["manual_events_dropped"], [
            {"event_id": 1000000, "time": 25.0,
             "reason": "no_matching_alias"}])
        warnings = [m for m in messages if "警告" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("対象プレイヤー", warnings[0])

    def test_pair_window_manual_add_warned_and_dropped(self):
        # Same killer/victim as scanner event 1, 0.5s later: the planner
        # drops the later one (1.5s pair window).
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 10.5,
             "killer": "PlayerA", "victim": "Enemy1", "assisters": []}])
        (_v, _m, plan, _f, _fp, _s), messages = \
            self._prepare(self._base_project(manual))
        self.assertNotIn("1000000", self._shot_events(plan))
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(plan["manual_events_dropped"], [
            {"event_id": 1000000, "time": 10.5,
             "reason": "dropped_by_planner"}])
        warnings = [m for m in messages if "警告" in m]
        self.assertEqual(len(warnings), 1)
        self.assertIn("1.5秒", warnings[0])

    def test_events_json_never_rewritten(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        before_events = _sha(self.events_json)
        before_manual = _sha(manual)
        self._prepare(self._base_project(manual))
        self.assertEqual(_sha(self.events_json), before_events)
        self.assertEqual(_sha(manual), before_manual)

    def test_notes_do_not_affect_planning(self):
        manual = self._write_manual(
            [{"id": "m1", "action": "add", "time": 20.0,
              "killer": "PlayerA", "victim": "Enemy3", "assisters": []}],
            notes={"m1": "見逃しキル"})
        (_v, _m, plan_noted, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(manual))
        plain = self._write_manual(
            [{"id": "m1", "action": "add", "time": 20.0,
              "killer": "PlayerA", "victim": "Enemy3", "assisters": []}],
            name="plain.json")
        (_v, _m, plan_plain, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(plain))
        self.assertEqual(plan_noted["shots"], plan_plain["shots"])
        self.assertEqual(plan_noted["manual_events_applied"],
                         plan_plain["manual_events_applied"])
        self.assertEqual(plan_noted["manual_events_dropped"],
                         plan_plain["manual_events_dropped"])
        self.assertNotIn("見逃しキル",
                         json.dumps(plan_noted, ensure_ascii=False))

    def test_duplicate_time_against_scanner_fails(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 10.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(manual))
        self.assertIn("統合に失敗", str(ctx.exception))

    def test_unknown_edit_target_fails(self):
        manual = self._write_manual([
            {"id": "m2", "action": "edit", "event_id": 999, "time": 12.0}])
        with self.assertRaises(PlanError):
            self._prepare(self._base_project(manual))

    def test_stale_edit_fails(self):
        manual = self._write_manual([
            {"id": "m2", "action": "edit", "event_id": 1, "time": 12.0,
             "original_time": 9.0}])
        with self.assertRaises(PlanError) as ctx:
            self._prepare(self._base_project(manual))
        self.assertIn("統合に失敗", str(ctx.exception))

    def test_riot_raw_shape_scanner_events(self):
        raw = {"events": [
            {"EventName": "ChampionKill", "EventID": 1, "EventTime": 10.0,
             "KillerName": "PlayerA", "VictimName": "Enemy1",
             "Assisters": []},
            {"EventName": "ChampionKill", "EventID": 2, "EventTime": 30.0,
             "KillerName": "Enemy2", "VictimName": "PlayerA",
             "Assisters": []},
            {"EventName": "TurretKill", "EventID": 3, "EventTime": 40.0,
             "KillerName": "PlayerA", "VictimName": "Turret",
             "Assisters": []}]}
        self.events_json.write_text(json.dumps(raw), encoding="utf-8")
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        (_v, _m, plan, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(manual))
        shots = self._shot_events(plan)
        self.assertIn("1000000", shots)
        self.assertIn("1", shots)
        self.assertNotIn("3", shots)
        self.assertEqual(plan["source_event_count"], 3)

    def test_empty_manual_events_list(self):
        manual = self._write_manual([])
        (_v, _m, plan, _f, _fp, _s), _msgs = \
            self._prepare(self._base_project(manual))
        self.assertEqual(self._shot_events(plan), {"1": 10.0})
        self.assertEqual(plan["manual_events_applied"], [])
        self.assertEqual(plan["manual_events_dropped"], [])

    def test_non_string_manual_events_json_fails(self):
        proj = self._base_project()
        proj["manual_events_json"] = 123
        with self.assertRaises(PlanError):
            self._prepare(proj)

    def test_merge_helper_returns_scanner_only_without_registration(self):
        merged, rows = project._merge_manual_events(
            self._base_project(), list(SCANNER_EVENTS))
        self.assertEqual(merged, SCANNER_EVENTS)
        self.assertEqual(rows, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
