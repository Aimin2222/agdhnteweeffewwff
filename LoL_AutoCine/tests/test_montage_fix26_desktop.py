"""fix26 desktop.py regressions: preview crash, poll isolation, Tk snapshots.

Synthetic fakes only (no real names / ids).  Most tests run headless
against Studio.__new__; the real-Tk test skips without a display and
runs under xvfb-run.
"""
import ast
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import desktop
from montage_studio.desktop import Studio


class FakeVar:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class ExplodingVar:
    """A Tk var stand-in that must never be read from a worker."""

    def get(self):
        raise AssertionError("Tk variable read from worker thread")

    def set(self, value):
        raise AssertionError("Tk variable written from worker thread")


class FakeButton:
    def __init__(self, fail=False):
        self.state = "normal"
        self.fail = fail

    def configure(self, state=None, **_kw):
        if self.fail:
            raise RuntimeError("synthetic configure failure")
        if state is not None:
            self.state = state


class FakeEffectsState:
    def __init__(self):
        self.effects = {"flash": 0.5}
        self.callout = True
        self.is_auto = False

    def effects_dict(self):
        return dict(self.effects)


def make_preview_studio(ready=False):
    studio = Studio.__new__(Studio)
    studio.running = False
    studio._preview_building = False
    studio.messages = queue.Queue()
    studio.instruction = FakeVar("synthetic instruction")
    studio.preset = FakeVar("auto")
    studio.effects_state = FakeEffectsState()
    studio.preview_build_btn = FakeButton()
    studio.simple_btn = FakeButton()
    studio.simple_oneclick_btn = FakeButton()
    studio.preview_play_btn = FakeButton()
    studio.preview_status = FakeVar("")
    studio.preview_state = SimpleNamespace(is_ready=lambda: ready)
    studio.logs = []
    studio.append = studio.logs.append
    studio._preview_project = lambda: {"input_mode": "both"}
    studio._active_kill_flow = lambda: None
    studio._is_simple_mode = lambda: True
    studio._preview_capture_scope = lambda project: "off"
    studio._cleanup_preview_draft = lambda: None
    studio.stop_preview = lambda silent=False: None
    studio._set_production_progress = lambda pct, label: pct
    studio._refresh_oneclick_button = (
        lambda: studio.simple_oneclick_btn.configure(state="normal"))
    # Deliberately no reveventsbtn: detailed editing was removed.
    assert not hasattr(studio, "reveventsbtn")
    return studio


class FakeThread:
    instances = []
    fail_start = False

    def __init__(self, target=None, daemon=None):
        self.target = target
        self.daemon = daemon
        FakeThread.instances.append(self)

    def start(self):
        if FakeThread.fail_start:
            raise RuntimeError("synthetic thread start failure")


def patched_threading():
    return patch.object(
        desktop, "threading",
        SimpleNamespace(Thread=FakeThread, Event=threading.Event))


class BuildPreviewTests(unittest.TestCase):
    def setUp(self):
        FakeThread.instances = []
        FakeThread.fail_start = False

    def test_build_preview_starts_worker_without_removed_button(self):
        studio = make_preview_studio()
        captured = {}
        studio._preview_worker = (
            lambda project, excluded, scope, snap:
            captured.update(project=project, excluded=excluded,
                            scope=scope, snap=snap))
        with patched_threading(), \
                patch.object(desktop, "kill_exclude_event_ids",
                             return_value=[7]):
            studio.build_preview()
            self.assertTrue(studio._preview_building)
            for btn in (studio.preview_build_btn, studio.simple_btn,
                        studio.simple_oneclick_btn,
                        studio.preview_play_btn):
                self.assertEqual(btn.state, "disabled")
            self.assertEqual(len(FakeThread.instances), 1)
            # Mutating GUI state after launch must not leak into the
            # snapshot the worker received.
            studio.instruction.set("changed later")
            studio.effects_state.effects["flash"] = 0.1
            FakeThread.instances[0].target()
        self.assertEqual(captured["excluded"], [7])
        self.assertEqual(captured["scope"], "off")
        self.assertEqual(captured["snap"]["instruction"],
                         "synthetic instruction")
        self.assertEqual(captured["snap"]["effects"], {"flash": 0.5})
        self.assertFalse(captured["snap"]["callout"])  # fix59 abolished
        self.assertFalse(captured["snap"]["effects_auto"])

    def assert_restored(self, studio, play_state="disabled"):
        self.assertFalse(studio._preview_building)
        self.assertEqual(studio.preview_build_btn.state, "normal")
        self.assertEqual(studio.simple_btn.state, "normal")
        self.assertEqual(studio.simple_oneclick_btn.state, "normal")
        self.assertEqual(studio.preview_play_btn.state, play_state)
        self.assertIn("失敗", studio.preview_status.get())
        self.assertTrue(any("失敗" in log for log in studio.logs))

    def test_build_preview_project_failure_restores(self):
        studio = make_preview_studio(ready=True)

        def boom():
            raise RuntimeError("synthetic project failure")
        studio._preview_project = boom
        with patched_threading():
            studio.build_preview()  # must not raise
        # A ready draft still exists, so play comes back enabled.
        self.assert_restored(studio, play_state="normal")
        self.assertEqual(FakeThread.instances, [])

    def test_build_preview_cleanup_failure_restores(self):
        studio = make_preview_studio()

        def boom():
            raise RuntimeError("synthetic cleanup failure")
        studio._cleanup_preview_draft = boom
        with patched_threading(), \
                patch.object(desktop, "kill_exclude_event_ids",
                             return_value=[]):
            studio.build_preview()
        self.assert_restored(studio)

    def test_build_preview_button_failure_restores_others(self):
        studio = make_preview_studio()
        studio.simple_btn = FakeButton(fail=True)
        with patched_threading(), \
                patch.object(desktop, "kill_exclude_event_ids",
                             return_value=[]):
            studio.build_preview()
        self.assertFalse(studio._preview_building)
        self.assertEqual(studio.preview_build_btn.state, "normal")
        self.assertEqual(studio.simple_oneclick_btn.state, "normal")
        self.assertEqual(studio.preview_play_btn.state, "disabled")
        self.assertIn("失敗", studio.preview_status.get())

    def test_build_preview_thread_start_failure_restores(self):
        studio = make_preview_studio()
        FakeThread.fail_start = True
        with patched_threading(), \
                patch.object(desktop, "kill_exclude_event_ids",
                             return_value=[]):
            studio.build_preview()
        self.assert_restored(studio)

    def test_restore_survives_oneclick_refresh_failure(self):
        studio = make_preview_studio()
        studio._preview_building = True
        for btn in (studio.preview_build_btn, studio.simple_btn,
                    studio.simple_oneclick_btn, studio.preview_play_btn):
            btn.state = "disabled"

        def boom():
            raise RuntimeError("synthetic refresh failure")
        studio._refresh_oneclick_button = boom
        studio._restore_preview_buttons()
        self.assertFalse(studio._preview_building)
        self.assertEqual(studio.preview_build_btn.state, "normal")
        self.assertEqual(studio.simple_btn.state, "normal")
        self.assertEqual(studio.simple_oneclick_btn.state, "normal")
        self.assertEqual(studio.preview_play_btn.state, "disabled")


def make_poll_studio():
    studio = Studio.__new__(Studio)
    studio.messages = queue.Queue()
    studio.status = FakeVar("")
    studio.logs = []
    studio.append = studio.logs.append
    studio.running = True
    studio.result = None
    studio.simple_btn = FakeButton()
    studio.simple_cancel_btn = FakeButton()
    studio.preview_build_btn = FakeButton()
    studio.preview_stop_btn = FakeButton()
    studio.preview_status = FakeVar("")
    studio.preview_state = SimpleNamespace(is_ready=lambda: False)
    studio._ffplay_proc = None
    studio._refresh_oneclick_button = lambda: None
    studio.after_calls = []
    studio.root = SimpleNamespace(
        after=lambda ms, fn: studio.after_calls.append((ms, fn)))
    return studio


class PollTests(unittest.TestCase):
    def test_bad_message_does_not_stop_later_messages(self):
        studio = make_poll_studio()
        # "result" with non-dict data raises inside the handler;
        # the malformed message raises on unpack; the progress
        # message after them must still be processed.
        studio.messages.put(("result", "not-a-dict"))
        studio.messages.put("malformed")
        studio.messages.put(("progress", "synthetic progress"))
        studio.poll()
        self.assertFalse(studio.running)
        self.assertEqual(studio.status.get(), "synthetic progress")
        self.assertIn("synthetic progress", studio.logs)
        errors = [log for log in studio.logs if "エラー" in log]
        self.assertEqual(len(errors), 2)
        self.assertEqual(studio.after_calls, [(150, studio.poll)])

    def test_empty_queue_is_normal_and_reregisters(self):
        studio = make_poll_studio()
        studio.poll()
        self.assertEqual(studio.logs, [])
        self.assertEqual(studio.after_calls, [(150, studio.poll)])

    def test_ffplay_check_failure_still_reregisters(self):
        studio = make_poll_studio()

        class BadProc:
            def poll(self):
                raise RuntimeError("synthetic ffplay failure")
        studio._ffplay_proc = BadProc()
        studio.messages.put(("progress", "synthetic progress"))
        studio.poll()
        self.assertIn("エラー", studio.status.get())
        self.assertTrue(any("プレビュー再生の確認" in log
                            for log in studio.logs))
        self.assertEqual(studio.after_calls, [(150, studio.poll)])

    def test_log_failure_still_sets_status_and_reregisters(self):
        studio = make_poll_studio()

        def bad_append(_msg):
            raise RuntimeError("synthetic log failure")
        studio.append = bad_append
        studio.messages.put(("result", "not-a-dict"))
        studio.poll()
        self.assertIn("エラー", studio.status.get())
        self.assertEqual(studio.after_calls, [(150, studio.poll)])


class PreviewWorkerSnapshotTests(unittest.TestCase):
    def run_worker(self, snapshot):
        studio = Studio.__new__(Studio)
        studio.messages = queue.Queue()
        studio.instruction = ExplodingVar()
        studio.preset = ExplodingVar()
        studio.effects_state = SimpleNamespace(
            effects_dict=lambda: (_ for _ in ()).throw(
                AssertionError("effects_state read from worker")),
            callout=True, is_auto=False)
        plan = {"shots": []}
        seen = {}

        def fake_choose(instruction, preset, model=None):
            seen["choose"] = (instruction, preset, model)
            return {"style": "synthetic"}, {}

        def fake_styles(plan_, style, effects=None, callout=False,
                        effects_auto=False):
            seen["styles"] = (effects, callout, effects_auto)
            return {}, None

        with patch.object(desktop, "prepare_preview_plan",
                          return_value=(None, None, plan, None, None, 0)), \
                patch.object(desktop, "timeline_model",
                             return_value={"shots": []}), \
                patch.object(desktop, "styles_for_plan", fake_styles), \
                patch.object(desktop, "_fingerprints", return_value={}), \
                patch.object(desktop, "draft_key", return_value="key"), \
                patch("montage_studio.direction.choose_direction",
                      fake_choose):
            studio._preview_worker({"input_mode": "replay_only"}, [],
                                   "off", snapshot)
        tags = []
        while not studio.messages.empty():
            tags.append(studio.messages.get_nowait()[0])
        return seen, tags

    def test_none_snapshot_uses_defaults_without_tk(self):
        seen, tags = self.run_worker(None)
        self.assertEqual(seen["choose"], ("", "auto", None))
        self.assertEqual(seen["styles"], ({}, False, True))
        self.assertEqual(tags, ["preview_plan", "preview_no_draft"])

    def test_partial_snapshot_fills_defaults(self):
        seen, _tags = self.run_worker({"instruction": "synthetic"})
        self.assertEqual(seen["choose"], ("synthetic", "auto", None))
        self.assertEqual(seen["styles"], ({}, False, True))


class DetectSyncSnapshotTests(unittest.TestCase):
    def make_studio(self, cached=None):
        studio = Studio.__new__(Studio)
        studio.fields = {"recording": ExplodingVar()}
        studio.same_match = ExplodingVar()
        studio.derived_sync = SimpleNamespace(
            get=lambda recording: cached,
            store=lambda recording, sync: None)
        return studio

    def test_snapshot_recording_uses_cache_without_tk(self):
        sentinel = object()
        studio = self.make_studio(cached=sentinel)
        sync, error = studio._detect_sync_sync(
            recording=" synthetic.mp4 ", same_match=True)
        self.assertIs(sync, sentinel)
        self.assertIsNone(error)

    def test_snapshot_same_match_false_without_tk(self):
        studio = self.make_studio(cached=None)
        sync, error = studio._detect_sync_sync(
            recording="synthetic.mp4", same_match=False)
        self.assertIsNone(sync)
        self.assertIn("同じ試合", error)

    def test_snapshot_empty_recording_without_tk(self):
        studio = self.make_studio()
        sync, error = studio._detect_sync_sync(
            recording="  ", same_match=True)
        self.assertIsNone(sync)
        self.assertIn("録画", error)


class LaunchSnapshotTests(unittest.TestCase):
    def test_events_revision_lambda_uses_snapshot(self):
        studio = Studio.__new__(Studio)
        studio.running = False
        studio._preview_building = False
        studio._ensure_manual_loaded = lambda: True
        studio.model = FakeVar("")
        studio.capture_scope = FakeVar("off")
        studio.instruction = FakeVar("synthetic instruction")
        studio.preset = FakeVar("auto")
        studio.manual_events = []
        captured = {}
        studio._launch = lambda job: captured.update(job=job)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = str(Path(tmp) / "manifest.json")
            manual = str(Path(tmp) / "manual.json")
            Path(manual).write_text("{}", encoding="utf-8")
            studio._manual_path = lambda: manual
            with patch.object(desktop.filedialog, "askopenfilename",
                              return_value=manifest), \
                    patch.object(desktop.filedialog, "asksaveasfilename",
                                 return_value=str(Path(tmp) / "out.mp4")):
                studio.start_events_revision()
            # GUI changes after launch must not reach the worker.
            studio.instruction.set("changed later")
            studio.preset.set("changed")
            seen = {}
            with patch.object(
                    desktop, "revise_events",
                    lambda *a, **kw: seen.update(kw)):
                captured["job"](threading.Event(), lambda s: None)
        self.assertEqual(seen["instruction"], "synthetic instruction")
        self.assertEqual(seen["preset"], "auto")

    def test_start_lambda_uses_effects_snapshot(self):
        studio = Studio.__new__(Studio)
        studio.running = False
        studio._preview_building = False
        studio.mode = FakeVar(desktop.MODE_AUTO)
        studio._is_simple_mode = lambda: True
        studio._hide_simple_sync_fail = lambda: None
        studio._ensure_manual_loaded = lambda: True
        studio.fields = {name: FakeVar("out.mp4" if name == "output"
                                       else "")
                         for name in ("recording", "output")}
        studio.deaths = FakeVar(False)
        studio.simple_include_assists = FakeVar(False)
        studio.auto_clock = FakeVar(False)
        studio.auto_sync = FakeVar(False)
        studio.same_match = FakeVar(False)
        studio.input_mode = FakeVar("both")
        studio.capture_scope = FakeVar("off")
        studio.climax_align = FakeVar(True)
        studio.climax_override = FakeVar("")
        studio.music_section_auto = FakeVar(True)
        studio.encoder_policy = FakeVar("auto")
        studio.output_mode = FakeVar("horizontal")
        studio.multiangle = FakeVar(True)
        studio.replayonly = FakeVar(True)
        studio.selected_preset = FakeVar("")
        studio.output_dir = FakeVar("")
        studio.manual_events = []
        studio._apply_simple_sync = lambda values: True
        studio._apply_dor_sync = lambda values: (None, None)
        studio.settings = lambda capture_scope=None: {
            "instruction": "", "preset": "auto"}
        studio._save_last_preset = lambda output: None
        studio._active_kill_flow = lambda: None
        studio.logs = []
        studio.append = studio.logs.append
        studio.effects_state = FakeEffectsState()
        captured = {}
        studio._launch = lambda job: captured.update(job=job)
        with patch.object(desktop, "project_from_fields",
                          return_value={"input_mode": "both"}), \
                patch.object(desktop, "kill_exclude_event_ids",
                             return_value=[]):
            studio.start()
        studio.effects_state.effects["flash"] = 0.1
        studio.effects_state.callout = False
        seen = {}
        with patch.object(desktop, "produce",
                          lambda *a, **kw: seen.update(kw)):
            captured["job"](threading.Event(), lambda s: None)
        self.assertEqual(seen["effects"], {"flash": 0.5})
        self.assertFalse(seen["callout"])  # fix59 abolished
        self.assertFalse(seen["effects_auto"])


class SourceGuardTests(unittest.TestCase):
    """No Tk reads inside worker bodies or _launch lambdas."""

    def test_no_tk_reads_in_workers_or_launch_lambdas(self):
        source = Path(desktop.__file__).read_text(encoding="utf-8")
        self.assertNotIn("reveventsbtn", source)
        tree = ast.parse(source)
        offenders = []

        def scan(node, where):
            for child in ast.walk(node):
                if isinstance(child, ast.Call) \
                        and isinstance(child.func, ast.Attribute) \
                        and child.func.attr in ("get", "set", "configure") \
                        and isinstance(child.func.value, ast.Attribute):
                    offenders.append((where, child.lineno,
                                      ast.unparse(child)[:80]))
                if isinstance(child, ast.Attribute) \
                        and child.attr == "effects_state" \
                        and isinstance(child.value, ast.Name) \
                        and child.value.id == "self":
                    offenders.append((where, child.lineno,
                                      "self.effects_state"))

        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "worker":
                scan(node, "worker")
            if isinstance(node, ast.Call) \
                    and isinstance(node.func, ast.Attribute) \
                    and node.func.attr == "_launch":
                scan(node, "_launch lambda")
        self.assertEqual(offenders, [])


class RealTkTests(unittest.TestCase):
    def test_real_studio_build_preview_failure_restores_buttons(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception as e:  # no display (headless run)
            self.skipTest(f"no display: {e}")
        root.withdraw()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                studio = Studio(root, projects_dir=tmp)
                self.assertFalse(hasattr(studio, "reveventsbtn"))

                def boom():
                    raise RuntimeError("synthetic project failure")
                studio._preview_project = boom
                studio.build_preview()  # must not raise / crash
                self.assertFalse(studio._preview_building)
                self.assertEqual(
                    str(studio.preview_build_btn.cget("state")), "normal")
                self.assertEqual(
                    str(studio.simple_btn.cget("state")), "normal")
                self.assertIn("失敗", studio.preview_status.get())
                # poll survives a bad message and re-registers.
                studio.messages.put(("result", "not-a-dict"))
                studio.messages.put(("progress", "synthetic progress"))
                studio.poll()
                self.assertEqual(studio.status.get(),
                                 "synthetic progress")
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
