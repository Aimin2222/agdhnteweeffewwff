"""fix26 core hardening (synthetic data only, no network).

Items: HUD restore guarantee, CameraDirector worker resilience,
ReplayAPI response validation / GET-only retry / size cap, scanner
event + partial-checkpoint validation and NaN match-length rejection.
"""
import json
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.camera import CameraDirector
from core.replay_api import (
    ReplayAPI, ReplayApiError, ReplayConnectionError)
from core.scanner import (
    _load_partial, _norm_event, dedupe_normalized_events,
    filter_scanned_events, scan_kills)
from montage_studio.hud import (
    ALL_FLAGS, HudSession, clear_pending_restore, hide_hud,
    hidden_hud, pending_restore, restore_hud)
from montage_studio.planner import PlanError
from montage_studio.replay_flow import (
    detect_current_replay, load_saved_scan, write_events_json)


# ---------------------------------------------------------------- HUD
class FakeHudApi:
    def __init__(self, state=None):
        self.state = dict(state or {})
        self.sent = []
        self.fail_render = False
        self.fail_set = False

    def render(self):
        if self.fail_render:
            raise RuntimeError("render down")
        return dict(self.state)

    def set_render(self, **kw):
        if self.fail_set:
            raise RuntimeError("set_render down")
        self.sent.append(dict(kw))
        self.state.update(kw)


class HudRestoreTests(unittest.TestCase):
    def setUp(self):
        clear_pending_restore()

    def tearDown(self):
        clear_pending_restore()

    def test_partial_render_dict_restores_every_flag(self):
        api = FakeHudApi({"interfaceAll": True, "interfaceChat": False})
        saved = hide_hud(api)
        self.assertEqual(set(saved), set(ALL_FLAGS))
        self.assertFalse(api.state["interfaceAll"])
        self.assertEqual(restore_hud(api, saved), {})
        # Present keys keep their original value, missing keys come
        # back visible instead of staying hidden.
        self.assertTrue(api.state["interfaceAll"])
        self.assertFalse(api.state["interfaceChat"])
        for flag in ALL_FLAGS:
            self.assertIn(flag, api.state)
        self.assertTrue(api.state["interfaceMinimap"])
        self.assertTrue(api.state["healthBarMinions"])

    def test_render_failure_still_restores_all_flags(self):
        api = FakeHudApi()
        api.fail_render = True
        saved = hide_hud(api)
        self.assertEqual(set(saved), set(ALL_FLAGS))
        api.fail_render = False
        restore_hud(api, saved)
        self.assertTrue(all(api.state[f] for f in ALL_FLAGS))

    def test_failed_hide_write_is_carried_over(self):
        api = FakeHudApi({"interfaceAll": True})
        api.fail_set = True
        # Legacy contract: {} so filming continues...
        self.assertEqual(hide_hud(api), {})
        # ...but the restoration is not forgotten.
        self.assertEqual(set(pending_restore()), set(ALL_FLAGS))
        api.fail_set = False
        self.assertEqual(restore_hud(api, {}), {})
        self.assertTrue(api.state["interfaceAll"])
        self.assertEqual(pending_restore(), {})

    def test_failed_restore_returns_owed_and_retries(self):
        api = FakeHudApi({"interfaceAll": True})
        saved = hide_hud(api)
        api.fail_set = True
        owed = restore_hud(api, saved)
        self.assertEqual(set(owed), set(ALL_FLAGS))
        self.assertFalse(api.state["interfaceAll"])  # still hidden
        api.fail_set = False
        self.assertEqual(restore_hud(api, owed), {})
        self.assertTrue(api.state["interfaceAll"])

    def test_context_manager_restores_on_exception(self):
        api = FakeHudApi({"interfaceAll": True})
        with self.assertRaises(RuntimeError):
            with hidden_hud(api) as session:
                self.assertTrue(session.hide_confirmed)
                self.assertFalse(api.state["interfaceAll"])
                raise RuntimeError("filming blew up")
        self.assertTrue(session.restored)
        self.assertTrue(api.state["interfaceAll"])

    def test_restore_failure_never_masks_body_exception(self):
        api = FakeHudApi({"interfaceAll": True})
        with self.assertRaisesRegex(RuntimeError, "body"):
            with hidden_hud(api) as session:
                api.fail_set = True
                raise RuntimeError("body failure")
        self.assertFalse(session.restored)
        self.assertEqual(set(session.pending), set(ALL_FLAGS))
        # Next session carries the owed restore over: it first puts
        # the HUD back, and its own restore returns to the original.
        api.fail_set = False
        with hidden_hud(api) as second:
            self.assertFalse(api.state["interfaceAll"])
        self.assertTrue(second.restored)
        self.assertTrue(api.state["interfaceAll"])
        self.assertEqual(pending_restore(), {})

    def test_session_separates_attempted_from_confirmed(self):
        api = FakeHudApi()
        api.fail_set = True
        session = HudSession(api).hide()
        self.assertTrue(session.hide_attempted)
        self.assertFalse(session.hide_confirmed)
        api.fail_set = False
        self.assertTrue(session.restore())
        self.assertTrue(session.restore())  # idempotent


# ------------------------------------------------------- CameraDirector
class FakeCameraApi:
    def __init__(self):
        self.lock = threading.Lock()
        self.speeds = []
        self.renders = []
        self.fail_speed_restore = 0
        self.block_first_render = None  # threading.Event to wait on
        self.render_entered = threading.Event()

    def playback(self):
        return {"time": 10.0, "length": 600.0, "paused": False,
                "speed": 1.0, "seeking": False}

    def set_render(self, **kw):
        with self.lock:
            self.renders.append(dict(kw))
            first = len(self.renders) == 1
        self.render_entered.set()
        if first and self.block_first_render is not None:
            self.block_first_render.wait(timeout=5.0)

    def set_playback(self, **kw):
        with self.lock:
            if kw.get("speed") == 1.0 and self.fail_speed_restore:
                self.fail_speed_restore -= 1
                raise RuntimeError("restore write failed")
            self.speeds.append(kw.get("speed"))


def fake_plan(speed=0.5, style="top"):
    return SimpleNamespace(
        style=style, rig=None, sel_name="", kill_time=10.0,
        camera_control_mode=None, smart_composition=False,
        speed_at=lambda t: speed,
        fov_at=lambda t: 60.0,
        offset_at=lambda t: (0.0, 0.0, 0.0),
        rotation_at=lambda t: None)


def wait_for(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class CameraDirectorTests(unittest.TestCase):
    def test_stop_restores_speed_and_restart_works(self):
        api = FakeCameraApi()
        director = CameraDirector(api, fake_plan(0.5))
        director.start()
        self.assertTrue(wait_for(lambda: any(v < 0.6 for v in api.speeds)))
        director.stop()
        self.assertEqual(api.speeds[-1], 1.0)
        # stop() -> start() must run again (the old _stop stayed set).
        api.speeds.clear()
        director.start()
        self.assertTrue(wait_for(lambda: any(v < 0.6 for v in api.speeds)))
        director.stop()
        self.assertEqual(api.speeds[-1], 1.0)

    def test_worker_survives_exceptions_with_backoff(self):
        api = FakeCameraApi()
        calls = {"n": 0}

        def flaky_speed(t):
            calls["n"] += 1
            if calls["n"] <= 1000:
                raise RuntimeError("plan exploded")
            return 0.5

        plan = fake_plan()
        plan.speed_at = flaky_speed
        director = CameraDirector(api, plan)
        director.start()
        time.sleep(0.4)
        # Backoff 50/100/200ms: a handful of attempts, not 144Hz.
        self.assertTrue(director._th.is_alive())
        self.assertGreaterEqual(director.errors, 2)
        self.assertLess(calls["n"], 20)
        # Recovery: once the plan works again the worker resumes.
        calls["n"] = 1000
        self.assertTrue(wait_for(lambda: any(v < 0.6 for v in api.speeds)))
        director.stop()
        self.assertEqual(api.speeds[-1], 1.0)

    def test_nan_plan_speed_never_sent(self):
        api = FakeCameraApi()
        director = CameraDirector(api, fake_plan(float("nan")))
        director.start()
        time.sleep(0.25)
        self.assertTrue(director._th.is_alive())
        self.assertGreaterEqual(director.errors, 1)
        self.assertTrue(all(math.isfinite(s) for s in api.speeds))
        director.stop()

    def test_stale_generation_cannot_write_after_restart(self):
        api = FakeCameraApi()
        release = threading.Event()
        api.block_first_render = release
        plan = fake_plan(0.5, style="cinema")
        director = CameraDirector(api, plan)
        director.start()
        self.assertTrue(api.render_entered.wait(timeout=3.0))
        # Old worker is stuck inside set_render.  Restart with a new
        # speed; the stuck worker must not write its 0.5 afterwards.
        plan.speed_at = lambda t: 0.25
        director.start()
        self.assertTrue(wait_for(lambda: any(v < 0.4 for v in api.speeds)))
        sent_before_release = len(api.speeds)
        release.set()
        time.sleep(0.3)
        # Nothing the stale worker could send (its speed was still
        # interpolating down from 1.0 toward 0.5) appears afterwards.
        self.assertTrue(all(v < 0.6
                            for v in api.speeds[sent_before_release:]))
        director.stop()
        self.assertEqual(api.speeds[-1], 1.0)

    def test_failed_speed_restore_retried_by_next_stop(self):
        api = FakeCameraApi()
        director = CameraDirector(api, fake_plan(0.5))
        director.start()
        self.assertTrue(wait_for(lambda: any(v < 0.6 for v in api.speeds)))
        api.fail_speed_restore = 1
        director.stop()   # 1x write fails, must not raise
        self.assertNotEqual(api.speeds[-1], 1.0)
        director.stop()   # retry succeeds
        self.assertEqual(api.speeds[-1], 1.0)


# ------------------------------------------------------------ ReplayAPI
class FakeResponse:
    def __init__(self, status=200, body=b"", will_close=False, headers=None):
        self.status = status
        self._body = body
        self.will_close = will_close
        self._headers = headers or {}

    def getheader(self, name):
        return self._headers.get(name)

    def read(self, amount=-1):
        if amount is None or amount < 0:
            amount = len(self._body)
        chunk, self._body = self._body[:amount], self._body[amount:]
        return chunk


class FakeConnection:
    def __init__(self, outcome):
        self.outcome = outcome  # FakeResponse or Exception
        self.requests = []
        self.closed = False

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body))
        if isinstance(self.outcome, Exception):
            raise self.outcome

    def getresponse(self):
        return self.outcome

    def close(self):
        self.closed = True


def api_with_connections(outcomes, **kw):
    api = ReplayAPI(base="http://127.0.0.1:2999", **kw)
    conns = [FakeConnection(o) for o in outcomes]
    queue = list(conns)
    api._open_connection = lambda: queue.pop(0)
    return api, conns


def json_response(payload, status=200):
    return FakeResponse(status, json.dumps(payload).encode("utf-8"))


class ReplayApiTests(unittest.TestCase):
    def test_get_retries_once_on_fresh_connection(self):
        api, conns = api_with_connections([
            ConnectionResetError("remote end closed connection"),
            json_response({"time": 1.0, "length": 60.0}),
        ])
        self.assertEqual(api.playback()["length"], 60.0)
        self.assertEqual(len(conns[0].requests), 1)
        self.assertEqual(len(conns[1].requests), 1)
        self.assertTrue(conns[0].closed)

    def test_get_gives_up_after_one_retry(self):
        api, conns = api_with_connections([
            ConnectionResetError("boom"), ConnectionResetError("boom"),
            json_response({"time": 1.0}),
        ])
        with self.assertRaises(ReplayConnectionError):
            api.playback()
        self.assertEqual(sum(len(c.requests) for c in conns), 2)

    def test_post_is_never_resent(self):
        api, conns = api_with_connections([
            ConnectionResetError("boom"), json_response({}),
        ])
        with self.assertRaises(ReplayConnectionError):
            api.set_playback(speed=0.5)
        self.assertEqual(sum(len(c.requests) for c in conns), 1)

    def test_http_error_is_not_retried(self):
        api, conns = api_with_connections([
            json_response({"error": "no"}, status=500),
            json_response({"time": 1.0}),
        ])
        with self.assertRaises(ReplayApiError) as cm:
            api.playback()
        self.assertNotIsInstance(cm.exception, ReplayConnectionError)
        self.assertEqual(sum(len(c.requests) for c in conns), 1)

    def test_invalid_json_raises_instead_of_empty(self):
        api, _ = api_with_connections([FakeResponse(200, b"<html>no")])
        with self.assertRaises(ReplayApiError):
            api.playback()

    def test_response_size_cap(self):
        api, _ = api_with_connections(
            [FakeResponse(200, b"x" * 100)], max_response_bytes=10)
        with self.assertRaises(ReplayApiError):
            api.get("/replay/playback")

    def test_declared_content_length_cap(self):
        api, _ = api_with_connections(
            [FakeResponse(200, b"{}", headers={"Content-Length": "9999"})],
            max_response_bytes=10)
        with self.assertRaises(ReplayApiError):
            api.get("/replay/playback")

    def test_empty_body_playback_is_empty_dict(self):
        api, _ = api_with_connections([FakeResponse(200, b"")])
        self.assertEqual(api.playback(), {})

    def test_playback_type_validation(self):
        for payload in ([1, 2], {"time": "10"}, {"length": float("nan")},
                        {"paused": "yes"}, {"speed": True}):
            api, _ = api_with_connections([json_response(payload)])
            with self.assertRaises(ReplayApiError, msg=repr(payload)):
                api.playback()

    def test_render_type_validation(self):
        for payload in ([], {"interfaceAll": "off"},
                        {"cameraPosition": {"x": 0, "y": "up", "z": 0}},
                        {"fieldOfView": "wide"},
                        {"selectionName": 42}):
            api, _ = api_with_connections([json_response(payload)])
            with self.assertRaises(ReplayApiError, msg=repr(payload)):
                api.render()

    def test_playerlist_type_validation(self):
        for payload in ({"players": []}, ["not-a-dict"],
                        [{"championName": 7}]):
            api, _ = api_with_connections([json_response(payload)])
            with self.assertRaises(ReplayApiError, msg=repr(payload)):
                api.playerlist()

    def test_events_type_validation(self):
        for payload in ([], {"Events": {}},
                        {"Events": [{"EventTime": "soon"}]},
                        {"Events": [{"Assisters": "Helper"}]},
                        {"Events": [{"EventID": 1.5}]}):
            api, _ = api_with_connections([json_response(payload)])
            with self.assertRaises(ReplayApiError, msg=repr(payload)):
                api.events()

    def test_outgoing_nan_rejected_before_send(self):
        api, conns = api_with_connections([json_response({})])
        with self.assertRaises(ReplayApiError):
            api.set_playback(speed=float("nan"))
        with self.assertRaises(ReplayApiError):
            api.seek(float("inf"))
        self.assertEqual(sum(len(c.requests) for c in conns), 0)


# -------------------------------------------------------------- Scanner
def raw_kill(eid=1, t=10.0, killer="Alpha", victim="Bravo", assisters=None):
    return {"EventID": eid, "EventName": "ChampionKill", "EventTime": t,
            "KillerName": killer, "VictimName": victim,
            "Assisters": [] if assisters is None else assisters}


class NormEventTests(unittest.TestCase):
    def test_valid_kill_normalizes(self):
        ne = _norm_event(raw_kill(3, 12.5, assisters=["Helper"]))
        self.assertEqual(ne, {"event_id": 3, "time": 12.5,
                              "killer": "Alpha", "victim": "Bravo",
                              "assisters": ["Helper"]})

    def test_invalid_kills_are_dropped_not_coerced(self):
        bad = [
            raw_kill(t=float("nan")), raw_kill(t=float("inf")),
            raw_kill(t="10.0"), raw_kill(t=-1.0), raw_kill(t=True),
            raw_kill(eid="1"), raw_kill(eid=-1), raw_kill(eid=True),
            raw_kill(killer=42), raw_kill(killer="  "),
            raw_kill(victim=None), raw_kill(assisters="Helper"),
            raw_kill(assisters=[42]), "not-a-dict", None,
            {"EventName": "ChampionKill"},
        ]
        for event in bad:
            self.assertIsNone(_norm_event(event), msg=repr(event))

    def test_non_kill_event_is_none(self):
        self.assertIsNone(_norm_event(
            {"EventID": 1, "EventName": "GameStart", "EventTime": 0.0}))

    def test_dedupe_drops_invalid_normalized_rows(self):
        events = [
            {"event_id": 1, "time": 10.0, "killer": "Alpha",
             "victim": "Bravo", "assisters": []},
            {"event_id": 2, "time": float("nan"), "killer": "Alpha",
             "victim": "Bravo", "assisters": []},
            {"event_id": 3, "time": 20.0, "killer": 42,
             "victim": "Bravo", "assisters": []},
            "junk",
        ]
        deduped, removed = dedupe_normalized_events(events)
        self.assertEqual([e["event_id"] for e in deduped], [1])
        self.assertEqual(removed, 0)

    def test_filter_drops_invalid_rows(self):
        events = [
            {"event_id": 1, "time": 10.0, "killer": "Alpha",
             "victim": "Bravo", "assisters": []},
            {"event_id": 2, "time": float("inf"), "killer": "Alpha",
             "victim": "Bravo", "assisters": []},
            None, 42,
            raw_kill(3, 30.0),
            raw_kill(4, float("nan")),
        ]
        kills = filter_scanned_events(events, None, "both")
        self.assertEqual([k.event_id for k in kills], [1, 3])


class PartialValidationTests(unittest.TestCase):
    def _write(self, root, payload):
        path = Path(root) / "match.scan-partial.json"
        if isinstance(payload, str):
            path.write_text(payload, encoding="utf-8")
        else:
            path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _payload(self, **over):
        payload = {"schema": "AC_MONTAGE_SCAN_PARTIAL_V1",
                   "length": 600.0, "last_time": 100.0,
                   "events": [raw_kill(1, 10.0), raw_kill(2, 20.0)]}
        payload.update(over)
        return payload

    def test_valid_partial_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, self._payload())
            loaded = _load_partial(path, 600.0)
            self.assertEqual(loaded[0], 100.0)
            self.assertEqual(len(loaded[1]), 2)

    def test_any_invalid_part_discards_partial(self):
        cases = [
            self._payload(length=float("nan")),
            self._payload(length="600"),
            self._payload(last_time=float("inf")),
            self._payload(last_time=True),
            self._payload(last_time=700.0),
            self._payload(schema="OTHER"),
            self._payload(events="nope"),
            self._payload(events=[raw_kill(1, float("nan"))]),
            self._payload(events=[raw_kill(1, 9999.0)]),
            self._payload(events=[raw_kill(1, 10.0, killer=42)]),
            self._payload(events=[raw_kill(1, 10.0, assisters="Helper")]),
            self._payload(events=[raw_kill(1, 10.0), raw_kill(1, 20.0)]),
            self._payload(events=[{"EventID": 1}]),
            "{truncated",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for payload in cases:
                path = self._write(tmp, payload)
                self.assertIsNone(_load_partial(path, 600.0),
                                  msg=repr(payload)[:120])

    def test_nan_expected_length_discards_partial(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self._write(tmp, self._payload())
            self.assertIsNone(_load_partial(path, float("nan")))


class AdvancingApi:
    """Playhead advances on poll; events() returns everything so far."""

    def __init__(self, length, events):
        self.length = length
        self.all_events = events
        self.t = 0.0
        self.paused = True
        self.speed = 1.0

    def playback(self):
        pb = {"time": self.t, "length": self.length,
              "paused": self.paused, "speed": self.speed,
              "seeking": False}
        if not self.paused:
            self.t += self.speed * 2.0
        return pb

    def set_playback(self, paused=None, speed=None):
        if paused is not None:
            self.paused = paused
        if speed is not None:
            self.speed = speed

    def seek(self, t, wait=6.0):
        self.t = float(t)
        return self.t

    def events(self):
        return [dict(e) for e in self.all_events
                if isinstance(e.get("EventTime"), (int, float))
                and e["EventTime"] <= self.t]


class ScanKillsValidationTests(unittest.TestCase):
    def test_nan_or_inf_or_string_length_rejected(self):
        for length in (float("nan"), float("inf"), "600", None, True, 0):
            api = AdvancingApi(length, [])
            with self.assertRaises(ReplayApiError, msg=repr(length)):
                scan_kills(api, None, poll=0.001, event_mode="both")

    def test_invalid_events_dropped_valid_kept(self):
        events = [raw_kill(1, 10.0), raw_kill(2, float("nan")),
                  raw_kill(3, 20.0, killer=42),
                  raw_kill(4, 30.0, victim="Charlie")]
        api = AdvancingApi(120.0, events)
        # The NaN-time event never satisfies EventTime <= t in the
        # fake, so also hand it over directly via a final collect:
        result = scan_kills(api, None, poll=0.001, event_mode="both")
        self.assertTrue(result.complete)
        self.assertEqual([e["event_id"] for e in result.events], [1, 4])

    def test_corrupt_partial_starts_from_beginning(self):
        events = [raw_kill(1, 10.0), raw_kill(2, 30.0, victim="Charlie")]
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "match.scan-partial.json"
            partial.write_text(json.dumps({
                "schema": "AC_MONTAGE_SCAN_PARTIAL_V1",
                "length": 120.0, "last_time": 60.0,
                "events": [raw_kill(1, float("nan"))],
            }), encoding="utf-8")
            api = AdvancingApi(120.0, events)
            result = scan_kills(api, None, poll=0.001,
                                event_mode="both", partial_path=partial)
        self.assertTrue(result.complete)
        self.assertEqual(result.resumed_from, 0.0)
        self.assertEqual([e["event_id"] for e in result.events], [1, 2])


class ReplayFlowValidationTests(unittest.TestCase):
    def _write_saved(self, root, length=600.0):
        rofl = Path(root) / "match000.rofl"
        rofl.write_bytes(b"")
        saved = Path(root) / "match000.scan-events.json"
        saved.write_text(json.dumps({
            "schema": "AC_MONTAGE_EVENT_EXPORT_V1", "complete": True,
            "length": length,
            "events": [{"event_id": 1, "time": 10.0, "killer": "Alpha",
                        "victim": "Bravo", "assisters": []}],
        }), encoding="utf-8")
        return rofl

    def test_saved_scan_nan_expected_length_never_matches(self):
        with tempfile.TemporaryDirectory() as tmp:
            rofl = self._write_saved(tmp)
            self.assertIsNotNone(load_saved_scan(rofl, 600.0))
            self.assertIsNone(load_saved_scan(rofl, float("nan")))
            self.assertIsNone(load_saved_scan(rofl, float("inf")))

    def test_saved_scan_nan_length_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            rofl = self._write_saved(tmp, length=float("nan"))
            self.assertIsNone(load_saved_scan(rofl, 600.0))

    def test_write_events_json_rejects_nan_length(self):
        result = SimpleNamespace(
            complete=True, length=float("nan"),
            events=[{"event_id": 1, "time": 10.0, "killer": "Alpha",
                     "victim": "Bravo", "assisters": []}])
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PlanError):
                write_events_json(result, Path(tmp) / "out.json")

    def test_detect_current_replay_nan_length_not_running(self):
        api = SimpleNamespace(
            playback=lambda: {"time": 1.0, "length": float("nan")},
            close=lambda: None)
        found = detect_current_replay(api=api, game_id=None, recent=[])
        self.assertFalse(found["running"])
        self.assertIsNone(found["length"])


if __name__ == "__main__":
    unittest.main()
