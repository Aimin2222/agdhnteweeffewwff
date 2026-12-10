"""Tests for kill-time manual add/edit, step 6 (revise() flow + overall QA).

New test file for DESIGN_KILL_TIME_EDIT.md section 4 and section 6
step 6. Existing tests/test_montage_*.py files and the step-2/3/4/5
test files are NOT edited (test-file policy, 2026-12-09).

Covers production.revise_events() with the real project.py /
planner.py / production.py (only the FFmpeg rendering layer is
faked: _render_bundle is patched so no real media is rendered, but
_load_parent, prepare(), the changed-shot detection, _finish and the
manifest writing all run for real):

* revise() picks up an edited manual event (time changed -> plan changes)
* revise() after a delete removes the kill from the plan
* revise() with no manual events behaves as before (identical shots)
* revise() does not rewrite events_json (or the manual file, or the parent)
* revise() with a parent that has 3D captures fails loudly (not supported yet)
* revise() with a missing manual file / no manual file fails loudly
* a parent produced before the _snapshot fix works via an explicit path
* _snapshot() preserves manual_events_json in the manifest project
* synthetic end-to-end fixture: GUI core add (build_manual_add) ->
  prepare() merge -> parent manifest -> GUI core edit
  (build_manual_edit) -> revise_events() -> revised manifest plan

What is NOT run here (needs Aimin's PC, batched later): real
recording + real music + real ROFL through produce()/revise_events(),
the Studio GUI (tkinter), the real _render_bundle segment reuse on
disk, and the existing 55 montage tests on the PC runner. The segment
reuse itself is exercised by test_montage_production.py on the PC;
here the dispatch (which shots are marked changed, parent vs full
re-render) is asserted through the _render_bundle call.

Run from this directory (the killtime-step6 staging root):
    python3 tests/test_montage_kill_time_revise_qa.py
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

from montage_studio import media, production, project
from montage_studio.direction import choose_direction, shot_style
from montage_studio.manual_add import build_manual_add
from montage_studio.manual_edit import build_manual_edit, save_manual_file
from montage_studio.planner import FPS, PlanError

# Fake ffprobe output: a 120-second recording/music file with one video
# and one audio stream. Same fixture as the step-5 plan-merge tests.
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
# Identity anchors: video time == match time, so the GUI core's
# video->match conversion is the identity in these tests.
ANCHORS = {"match0": 0.0, "video0": 0.0, "match1": 60.0, "video1": 60.0}


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ReviseEventsTestCase(unittest.TestCase):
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
        # Fake ffmpeg/ffprobe binaries (empty files): _engine() hashes
        # them, so they must exist on disk.
        self.ffmpeg = self.root / "ffmpeg"
        self.ffprobe = self.root / "ffprobe"
        self.ffmpeg.write_bytes(b"")
        self.ffprobe.write_bytes(b"")
        self._tools = patch.object(
            media, "tools",
            return_value=(str(self.ffmpeg), str(self.ffprobe)))
        self._probe = patch.object(
            media, "probe", return_value=FAKE_PROBE)
        self._tools.start()
        self._probe.start()
        self.addCleanup(self._tools.stop)
        self.addCleanup(self._probe.stop)
        # Fake the FFmpeg rendering layer only: _render_bundle is patched
        # so no real media is rendered, but everything around it
        # (_load_parent, prepare(), changed detection, _finish) is real.
        self.render_calls = []
        self._render = patch.object(
            production, "_render_bundle", side_effect=self._fake_render)
        self._render.start()
        self.addCleanup(self._render.stop)
        self.addCleanup(self._tmp.cleanup)

    # -- fixtures ----------------------------------------------------

    def _fake_render(self, root, proj, plan, styles, captures, assets,
                     engine, ffmpeg, ffprobe, start, stop, progress,
                     *, parent=None, parent_root=None, changed=None):
        """Stand-in for production._render_bundle (FFmpeg boundary).

        Records the dispatch (parent / changed) so the tests can assert
        which shots revise_events() marked changed, and builds plausible
        segment rows + a real candidate file so _finish() runs for real.
        """
        self.render_calls.append({
            "parent": parent,
            "changed": set(changed) if changed else set(),
            "captures": captures,
            "shot_ids": [s["shot_id"] for s in plan["shots"]]})
        rows = []
        for i, shot in enumerate(plan["shots"]):
            sid = shot["shot_id"]
            name = f"segment-{i:04d}.mov"
            seg = Path(root) / name
            seg.write_bytes(b"")
            key = production._key(
                shot, styles[sid], captures.get(sid), assets, engine)
            n = shot["output_end"] - shot["output_start"]
            rows.append({
                "shot_id": sid, "filename": name, "cache_key": key,
                "file": production._file_info(seg),
                "reused": bool(parent is not None
                               and sid not in (changed or set())),
                "qa": {"status": "PASS", "frames": n,
                       "freeze_candidate": False},
                "cutaway_ranges": []})
        candidate = Path(root) / "candidate.mp4"
        candidate.write_bytes(b"")
        qa = {"status": "PASS", "checks": {"video": True, "audio": True},
              "segment_count": len(rows),
              "reused_segments": sum(r["reused"] for r in rows),
              "repaired_segments": 0, "freeze_candidate_shots": [],
              "captured_shots": len(captures),
              "music_used_seconds": plan["duration_frames"] / FPS,
              "music_scope":
                  "SELECTED_SHOTS_CONTINUOUS_SECTION_NOT_FULL_TRACK_GUARANTEE",
              "capture_visual_review": "NOT_RUN"}
        return rows, candidate, qa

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
                "sync": dict(ANCHORS),
                "music_start": 0,
                "beats": list(BEATS)}
        if manual_path is not None:
            proj["manual_events_json"] = str(manual_path)
        return proj

    def _prepare(self, proj):
        return project.prepare(proj, progress=lambda s: None)

    @staticmethod
    def _shot_events(plan):
        """{event id (str): match_time} over all shots in the plan."""
        out = {}
        for shot in plan["shots"]:
            for event in shot["events"]:
                out[event["id"]] = event["match_time"]
        return out

    def _build_parent(self, proj, with_captures=False):
        """Build a valid parent manifest (as produce() would) from a
        prepare() plan, with real hashes throughout so _load_parent()
        accepts it. Returns (manifest_path, parent_project, parent_plan).

        The parent project is snapshotted with production._snapshot(),
        so a manual_events_json registration is preserved in the
        manifest project (the step-6 _snapshot fix).
        """
        _video, _music, plan, _ff, _fp, start = self._prepare(proj)
        plan["scope"] = "RECORDING_PRODUCTION"
        snap = production._snapshot(proj)
        assets = production._fingerprints(snap)
        engine = production._engine(str(self.ffmpeg), str(self.ffprobe))
        style, _direction = choose_direction("", "auto")
        styles = {s["shot_id"]: shot_style(style, s)
                  for s in plan["shots"]}
        bundle = self.root / "parent.autocine"
        bundle.mkdir()
        captures = {}
        if with_captures:
            # Valid capture entries for shot-001 (the first shot):
            # real files + PASS_CAPTURE_MEASUREMENT_ONLY, as
            # _verify_capture_entries() requires.
            video = bundle / "shot-001-capture.mp4"
            audio = bundle / "shot-001-capture.wav"
            video.write_bytes(b"")
            audio.write_bytes(b"")
            captures = {"shot-001": {
                "video": "shot-001-capture.mp4",
                "audio": "shot-001-capture.wav",
                "video_info": production._file_info(video),
                "audio_info": production._file_info(audio),
                "qa": {"status": "PASS_CAPTURE_MEASUREMENT_ONLY"}}}
        rows = []
        for i, shot in enumerate(plan["shots"]):
            sid = shot["shot_id"]
            name = f"segment-{i:04d}.mov"
            seg = bundle / name
            seg.write_bytes(b"")
            key = production._key(
                shot, styles[sid], captures.get(sid), assets, engine)
            rows.append({
                "shot_id": sid, "filename": name, "cache_key": key,
                "file": production._file_info(seg), "reused": False,
                "qa": {"status": "PASS",
                       "frames": shot["output_end"] - shot["output_start"],
                       "freeze_candidate": False},
                "cutaway_ranges": []})
        out = self.root / "parent.mp4"
        out.write_bytes(b"")
        manifest = {
            "schema": production.SCHEMA,
            "status": "PASS_LOCAL_MEDIA_CANDIDATE",
            "project": snap, "assets": assets, "engine": engine,
            "plan": plan, "styles": styles, "segments": rows,
            "captures": captures, "music_start": start,
            "direction": {"requested": style, "instruction": "",
                          "preset": "auto", "provider": "RULES",
                          "model_started": False},
            "qa": {"status": "PASS",
                   "checks": {"video": True, "audio": True}},
            "parent": None,
            "output": {"path": str(out),
                       **production._file_info(out)},
            "windows_replay_capture":
                "MEASURED_CANDIDATE_VISUAL_QA_NOT_RUN" if captures
                else "NOT_RUN",
            "formal_montage_acceptance": False}
        production._json_write(bundle / "manifest.json", manifest)
        production._json_write(bundle / "complete.json", {
            "schema": production.SCHEMA,
            "manifest_sha256": production._sha(bundle / "manifest.json"),
            "output_sha256": manifest["output"]["sha256"]})
        return bundle / "manifest.json", snap, plan

    def _revise(self, manifest, out_name, **kwargs):
        out = self.root / out_name
        result = production.revise_events(
            str(manifest), str(out), str(self.ffmpeg), str(self.ffprobe),
            progress=lambda s: None, **kwargs)
        return result, production._json_read(result["manifest"])

    # -- revise() flow ----------------------------------------------

    def test_revise_events_picks_up_edited_time(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, parent_plan = self._build_parent(proj)
        self.assertEqual(self._shot_events(parent_plan)["1000000"], 20.0)
        parent_sha = _sha(manifest)
        parent_mp4_sha = _sha(self.root / "parent.mp4")
        events_sha = _sha(self.events_json)
        manual_sha_before = _sha(manual)
        # The user edits the kill from 20.0s to 22.0s in the GUI list.
        self._write_manual([
            {"id": "m1", "action": "add", "time": 22.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        result, new = self._revise(manifest, "revised.mp4")
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertEqual(self._shot_events(new["plan"])["1000000"], 22.0)
        self.assertEqual(new["plan"]["manual_events_applied"], [1000000])
        self.assertEqual(new["plan"]["manual_events_dropped"], [])
        self.assertEqual(new["parent"]["manifest_sha256"], parent_sha)
        self.assertEqual(new["plan"]["revision"]["replanned"], True)
        self.assertEqual(new["plan"]["revision"]["structure_changed"], False)
        # Only the shot holding the edited kill is re-rendered; the
        # earlier scanner-kill shot is reused by cache-key hash.
        self.assertEqual(new["plan"]["revision"]["changed_shots"],
                         ["shot-002"])
        self.assertEqual(self.render_calls[-1]["changed"], {"shot-002"})
        self.assertIsNotNone(self.render_calls[-1]["parent"])
        self.assertEqual(new["qa"]["reused_segments"], 1)
        # Nothing the user owns is rewritten: scanner output, manual
        # file, parent manifest and parent MP4 are all untouched.
        self.assertEqual(_sha(self.events_json), events_sha)
        self.assertNotEqual(_sha(manual), manual_sha_before)  # the edit
        self.assertEqual(_sha(manifest), parent_sha)
        self.assertEqual(_sha(self.root / "parent.mp4"), parent_mp4_sha)
        self.assertTrue(Path(result["output"]).is_file())

    def test_revise_events_after_delete_removes_kill(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, parent_plan = self._build_parent(proj)
        self.assertIn("1000000", self._shot_events(parent_plan))
        # The user deletes the manual kill in the GUI list; the file
        # now holds no entries. The re-plan has one fewer shot, so the
        # shot list changed -- but the surviving scanner-kill shot is
        # positionally reusable (its content hashes identically).
        self._write_manual([])
        result, new = self._revise(manifest, "revised.mp4")
        self.assertNotIn("1000000", self._shot_events(new["plan"]))
        self.assertEqual(self._shot_events(new["plan"]), {"1": 10.0})
        self.assertEqual(len(new["plan"]["shots"]), 1)
        self.assertEqual(new["plan"]["manual_events_applied"], [])
        self.assertEqual(new["plan"]["revision"]["structure_changed"], True)
        self.assertEqual(new["plan"]["revision"]["changed_shots"], [])
        self.assertEqual(self.render_calls[-1]["changed"], set())
        self.assertIsNotNone(self.render_calls[-1]["parent"])
        self.assertEqual(new["qa"]["reused_segments"], 1)

    def test_revise_events_no_manual_behaves_as_before(self):
        manual = self._write_manual([])
        proj = self._base_project(manual)
        manifest, _snap, parent_plan = self._build_parent(proj)
        result, new = self._revise(manifest, "revised.mp4")
        # Same events, same beats, same preferences: the re-planned
        # shots are identical, so nothing is re-rendered. (Compare via
        # canonical JSON: the new plan comes back through a JSON
        # round-trip, which turns the make_plan event tuples into lists.)
        self.assertEqual(
            json.dumps(new["plan"]["shots"], ensure_ascii=False,
                       sort_keys=True),
            json.dumps(parent_plan["shots"], ensure_ascii=False,
                       sort_keys=True))
        self.assertEqual(self._shot_events(new["plan"]), {"1": 10.0})
        self.assertEqual(new["plan"]["revision"]["changed_shots"], [])
        self.assertEqual(self.render_calls[-1]["changed"], set())
        self.assertIsNotNone(self.render_calls[-1]["parent"])
        self.assertEqual(new["qa"]["reused_segments"],
                         len(parent_plan["shots"]))

    def test_revise_events_structural_change_full_rerender(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, parent_plan = self._build_parent(proj)
        self.assertEqual(len(parent_plan["shots"]), 2)
        # The user adds a second manual kill far away: the re-plan has
        # one more shot, so positional segment reuse cannot apply.
        self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []},
            {"id": "m2", "action": "add", "time": 40.0,
             "killer": "PlayerA", "victim": "Enemy4", "assisters": []}])
        result, new = self._revise(manifest, "revised.mp4")
        self.assertEqual(len(new["plan"]["shots"]), 3)
        shots = self._shot_events(new["plan"])
        self.assertEqual(shots["1000000"], 20.0)
        self.assertEqual(shots["1000001"], 40.0)
        self.assertEqual(new["plan"]["manual_events_applied"],
                         [1000000, 1000001])
        self.assertEqual(new["plan"]["revision"]["structure_changed"], True)
        self.assertEqual(new["plan"]["revision"]["changed_shots"],
                         ["shot-001", "shot-002", "shot-003"])
        # Full re-render: no parent passed to the render layer.
        self.assertIsNone(self.render_calls[-1]["parent"])
        self.assertEqual(new["qa"]["reused_segments"], 0)

    def test_revise_events_does_not_rewrite_inputs(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, _plan = self._build_parent(proj)
        before = {p: _sha(p) for p in
                  (self.events_json, manual, self.recording, self.music)}
        parent_manifest_sha = _sha(manifest)
        self._revise(manifest, "revised.mp4")
        for p, digest in before.items():
            self.assertEqual(_sha(p), digest, str(p))
        self.assertEqual(_sha(manifest), parent_manifest_sha)

    def test_revise_events_missing_manual_file_fails_loudly(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, _plan = self._build_parent(proj)
        # The manual file was deleted after the production.
        manual.unlink()
        with self.assertRaises(PlanError) as ctx:
            self._revise(manifest, "revised.mp4")
        self.assertIn("手動イベントファイルが読めません", str(ctx.exception))

    def test_revise_events_without_manual_registration_fails(self):
        # A parent produced with no manual events at all: there is no
        # file to re-plan from.
        proj = self._base_project()
        manifest, _snap, _plan = self._build_parent(proj)
        with self.assertRaises(PlanError) as ctx:
            self._revise(manifest, "revised.mp4")
        self.assertIn("手動イベントファイルが指定されていません",
                      str(ctx.exception))

    def test_revise_events_explicit_path_for_old_parent(self):
        # A parent produced BEFORE the _snapshot fix has no
        # manual_events_json in its project: an explicit path still works.
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, snap, _plan = self._build_parent(proj)
        del snap["manual_events_json"]
        # _json_write is create-only ("x"), so rewrite the manifest
        # with a plain write after removing the key.
        current = production._json_read(manifest)
        current["project"] = snap
        manifest.write_text(json.dumps(current, ensure_ascii=False,
                                       allow_nan=False, indent=2) + "\n",
                            encoding="utf-8")
        # Repair complete.json: the manifest file changed, so its sha
        # must be re-bound (the recorded output sha is unchanged).
        (manifest.parent / "complete.json").write_text(
            json.dumps({
                "schema": production.SCHEMA,
                "manifest_sha256": production._sha(manifest),
                "output_sha256": current["output"]["sha256"]},
                ensure_ascii=False, allow_nan=False, indent=2) + "\n",
            encoding="utf-8")
        result, new = self._revise(
            manifest, "revised.mp4", manual_events_json=str(manual))
        self.assertEqual(self._shot_events(new["plan"])["1000000"], 20.0)
        self.assertEqual(new["plan"]["manual_events_applied"], [1000000])

    def test_revise_events_with_captures_fails_loudly(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        proj = self._base_project(manual)
        manifest, _snap, _plan = self._build_parent(
            proj, with_captures=True)
        with self.assertRaises(PlanError) as ctx:
            self._revise(manifest, "revised.mp4")
        self.assertIn("3D撮影ありの制作は", str(ctx.exception))
        self.assertIn("未対応", str(ctx.exception))

    def test_snapshot_preserves_manual_events_json(self):
        manual = self._write_manual([
            {"id": "m1", "action": "add", "time": 20.0,
             "killer": "PlayerA", "victim": "Enemy3", "assisters": []}])
        snap = production._snapshot(self._base_project(manual))
        self.assertEqual(snap["manual_events_json"], str(manual))
        snap2 = production._snapshot(self._base_project())
        self.assertNotIn("manual_events_json", snap2)

    # -- synthetic end-to-end fixture -------------------------------

    def test_e2e_gui_add_prepare_revise(self):
        """Full flow with synthetic fixtures only: GUI core add ->
        prepare() merge -> parent manifest -> GUI core edit ->
        revise_events() -> revised manifest plan.

        No real recording, music, ROFL or tkinter is needed on this VM.
        """
        # 1. The user adds a kill in the GUI at video time 20.0s.
        entries, match_time, _warnings = build_manual_add(
            [], 20.0, ANCHORS, "PlayerA", "Enemy3")
        self.assertEqual(match_time, 20.0)
        manual = self.root / "manual.json"
        save_manual_file(str(manual), entries, {})
        # 2. prepare() merges it into the plan.
        proj = self._base_project(manual)
        _video, _music, plan, _ff, _fp, _start = self._prepare(proj)
        self.assertEqual(self._shot_events(plan)["1000000"], 20.0)
        # 3. A parent production is built from that plan.
        manifest, _snap, parent_plan = self._build_parent(proj)
        self.assertEqual(self._shot_events(parent_plan)["1000000"], 20.0)
        events_sha = _sha(self.events_json)
        # 4. The user edits the kill to 22.0s in the GUI list.
        entries2, _notes, match_time2, _warnings2 = build_manual_edit(
            entries, "m1", 22.0, ANCHORS,
            killer="PlayerA", victim="Enemy3", note="")
        self.assertEqual(match_time2, 22.0)
        save_manual_file(str(manual), entries2, {})
        # 5. revise_events() re-plans from the edited file.
        result, new = self._revise(manifest, "revised.mp4")
        self.assertEqual(result["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertEqual(self._shot_events(new["plan"])["1000000"], 22.0)
        self.assertEqual(new["plan"]["manual_events_applied"], [1000000])
        self.assertEqual(new["plan"]["manual_events_dropped"], [])
        # 6. The revised output is consistent: valid schema/status,
        # linked to the parent, scanner output untouched, and the
        # manual marker never leaks into the plan.
        self.assertEqual(new["schema"], production.SCHEMA)
        self.assertEqual(new["status"], "PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertEqual(new["parent"]["manifest_sha256"], _sha(manifest))
        self.assertEqual(_sha(self.events_json), events_sha)
        for shot in new["plan"]["shots"]:
            for event in shot["events"]:
                self.assertNotIn("source", event)
        self.assertTrue(Path(result["output"]).is_file())
        self.assertTrue(Path(result["manifest"]).is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
