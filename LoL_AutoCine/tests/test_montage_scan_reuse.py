"""Saved-scan reuse, connection-lost guidance, safer scan start.

Regression for the real-machine failure (2026-12-11): after an app
restart the in-memory scan cache was gone, so the same ROFL was
re-scanned at 8x and the LoL client died mid-playback with
"GET /replay/playback -> Remote end closed connection without
response", even though a complete scan-events.json already sat
beside the ROFL.  A complete saved scan whose length matches the
live replay must be reused instead of re-scanning; same-match
verification still runs on the reused events.  Connection failures
must surface as Japanese guidance, not the raw English exception.
The scan must also start gently (settle wait + speed ramp) instead
of seek(0) + 8x immediately after load.

Synthetic data only; no real player names.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.players import parse_players
from core.replay_api import (
    ReplayApiError,
    ReplayConnectionError,
    connection_lost_message,
    is_connection_error,
)
from core.scanner import DEFAULT_SCAN_SPEED, scan_kills
from montage_studio.live_capture import Backend, collect_event_export
from montage_studio.planner import PlanError
from montage_studio.replay_flow import (
    fetch_players,
    load_saved_scan,
    scan_match,
)

LENGTH = 120.0
EVENTS = [
    {"event_id": 2, "time": 10.0, "killer": "Alpha", "victim": "Bravo",
     "assisters": []},
    {"event_id": 5, "time": 40.0, "killer": "Bravo", "victim": "Alpha",
     "assisters": ["Charlie"]},
    {"event_id": 9, "time": 90.0, "killer": "Alpha", "victim": "Charlie",
     "assisters": []},
]
CONNECTION_TEXT = ("GET /replay/playback -> Remote end closed "
                   "connection without response")


def write_saved(rofl, **overrides):
    data = {"schema": "AC_MONTAGE_EVENT_EXPORT_V1", "complete": True,
            "length": LENGTH, "events": [dict(e) for e in EVENTS],
            "identity": "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED"}
    data.update(overrides)
    path = Path(rofl).with_name(Path(rofl).stem + ".scan-events.json")
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class LengthOnlyAPI:
    """playback() reports the length; any scan attempt fails loudly."""

    def __init__(self, length=LENGTH):
        self._length = length

    def playback(self):
        return {"time": 0.0, "length": self._length, "paused": True,
                "seeking": False, "speed": 1.0}

    def events(self):
        raise AssertionError("saved scan must be reused, not re-scanned")

    def set_playback(self, **kw):
        raise AssertionError("saved scan must be reused, not re-scanned")

    def seek(self, t, wait=6.0):
        raise AssertionError("saved scan must be reused, not re-scanned")


class AdvancingAPI:
    """Instant playback to the end, like the replay_flow fake."""

    def __init__(self, length=LENGTH):
        self._length = length
        self._t = 0.0
        self.scanned = False

    def playback(self):
        self._t = min(self._length, self._t + 60.0)
        return {"time": self._t, "length": self._length,
                "paused": False, "seeking": False, "speed": 8.0}

    def set_playback(self, **kw):
        self.scanned = True

    def seek(self, t, wait=6.0):
        self._t = float(t)
        return self._t

    def events(self):
        return [{"EventID": e["event_id"], "EventName": "ChampionKill",
                 "EventTime": e["time"], "KillerName": e["killer"],
                 "VictimName": e["victim"], "Assisters": e["assisters"]}
                for e in EVENTS if e["time"] <= self._t]


class LoadSavedScanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rofl = Path(self._tmp.name) / "match123.rofl"
        self.rofl.write_bytes(b"fixture")

    def tearDown(self):
        self._tmp.cleanup()

    def test_complete_matching_length_is_reused(self):
        write_saved(self.rofl)
        result = load_saved_scan(str(self.rofl), LENGTH)
        self.assertIsNotNone(result)
        self.assertTrue(result.complete)
        self.assertTrue(result.reused)
        self.assertEqual(result.length, LENGTH)
        self.assertEqual([e["event_id"] for e in result.events], [2, 5, 9])

    def test_missing_file_returns_none(self):
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))

    def test_length_mismatch_returns_none(self):
        write_saved(self.rofl, length=LENGTH + 30.0)
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))

    def test_incomplete_returns_none(self):
        write_saved(self.rofl, complete=False)
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))

    def test_corrupt_json_returns_none(self):
        path = write_saved(self.rofl)
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))

    def test_wrong_schema_and_empty_events_return_none(self):
        write_saved(self.rofl, schema="OTHER")
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))
        write_saved(self.rofl, events=[])
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))

    def test_duplicate_ids_and_bad_rows_return_none(self):
        dup = [dict(EVENTS[0]), dict(EVENTS[0])]
        write_saved(self.rofl, events=dup)
        loaded = load_saved_scan(str(self.rofl), LENGTH)
        self.assertIsNotNone(loaded)
        self.assertEqual(len(loaded.events), 1)  # duplicate removed
        write_saved(self.rofl, events=[{"event_id": 1, "time": "soon",
                                        "killer": "Alpha",
                                        "victim": "Bravo",
                                        "assisters": []}])
        self.assertIsNone(load_saved_scan(str(self.rofl), LENGTH))


class ScanMatchReuseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.rofl = Path(self._tmp.name) / "match123.rofl"
        self.rofl.write_bytes(b"fixture")

    def tearDown(self):
        self._tmp.cleanup()

    def test_saved_scan_reused_without_scanning(self):
        write_saved(self.rofl)
        seen = []
        result = scan_match(LengthOnlyAPI(),
                            progress=lambda *a: seen.append(a),
                            rofl_path=str(self.rofl))
        self.assertTrue(result.reused)
        self.assertEqual([e["event_id"] for e in result.events], [2, 5, 9])
        self.assertEqual(seen[-1][0], 100.0)

    def test_length_mismatch_rescans(self):
        write_saved(self.rofl, length=LENGTH + 30.0)
        api = AdvancingAPI()
        result = scan_match(api, rofl_path=str(self.rofl))
        self.assertTrue(api.scanned)
        self.assertFalse(result.reused)
        self.assertTrue(result.complete)
        self.assertEqual([e["event_id"] for e in result.events], [2, 5, 9])

    def test_no_saved_file_rescans(self):
        api = AdvancingAPI()
        result = scan_match(api, rofl_path=str(self.rofl))
        self.assertTrue(api.scanned)
        self.assertFalse(result.reused)


class ConnectionLostTests(unittest.TestCase):
    def test_is_connection_error_patterns(self):
        self.assertTrue(is_connection_error(
            ReplayConnectionError(CONNECTION_TEXT)))
        self.assertTrue(is_connection_error(
            ReplayApiError(CONNECTION_TEXT)))
        self.assertTrue(is_connection_error(
            ReplayApiError("GET /replay/playback -> [WinError 10061] "
                           "connection refused")))
        self.assertFalse(is_connection_error(ReplayApiError("boom")))
        self.assertFalse(is_connection_error(
            ReplayApiError("GET /replay/playback -> HTTP 500")))

    def test_message_keeps_original_for_log(self):
        msg = connection_lost_message(ReplayApiError(CONNECTION_TEXT))
        self.assertIn("リプレイとの接続が切れました", msg)
        self.assertIn("LoLクライアントが落ちていないか確認して", msg)
        self.assertIn("リプレイを再生し直して", msg)
        self.assertIn(CONNECTION_TEXT, msg)

    def test_scan_match_connection_error_is_japanese(self):
        class DeadAPI:
            def playback(self):
                raise ReplayConnectionError(CONNECTION_TEXT)

        with self.assertRaises(PlanError) as cm:
            scan_match(DeadAPI(), rofl_path="/tmp/Replays/match123.rofl")
        self.assertIn("リプレイとの接続が切れました", str(cm.exception))
        self.assertIn(CONNECTION_TEXT, str(cm.exception))

    def test_scan_match_mid_scan_connection_error_is_japanese(self):
        class DyingAPI(AdvancingAPI):
            def events(self):
                raise ReplayConnectionError(CONNECTION_TEXT)

        with self.assertRaises(PlanError) as cm:
            scan_match(DyingAPI())
        self.assertIn("リプレイとの接続が切れました", str(cm.exception))

    def test_scan_match_plain_api_error_unchanged(self):
        class BoomAPI(AdvancingAPI):
            def events(self):
                raise ReplayApiError("boom")

        with self.assertRaisesRegex(PlanError, "boom"):
            scan_match(BoomAPI())

    def test_fetch_players_connection_error_is_japanese(self):
        class DeadAPI:
            def wait_ready(self, timeout=120.0, interval=1.5, stop=None):
                return True

            def playerlist(self):
                raise ReplayConnectionError(CONNECTION_TEXT)

        with self.assertRaises(PlanError) as cm:
            fetch_players(DeadAPI())
        self.assertIn("リプレイとの接続が切れました", str(cm.exception))

    def test_collect_event_export_connection_error_is_japanese(self):
        roster = []
        for i in range(10):
            team = "ORDER" if i < 5 else "CHAOS"
            roster.append({
                "riotIdGameName": f"Player{i}", "riotIdTagLine": f"T{i}",
                "riotId": f"Player{i}#T{i}", "summonerName": f"Player{i}",
                "championName": f"Champ{i}",
                "rawChampionName": f"game_character_displayname_Champ{i}",
                "team": team})
        pb = {"time": 1.0, "length": LENGTH, "paused": True,
              "speed": 1.0, "seeking": False}
        state = {"selectionName": "Champ0", "cameraMode": "top",
                 "cameraAttached": True,
                 "selectionOffset": {"x": 0., "y": 0., "z": 0.},
                 "cameraRotation": {"x": 0., "y": 50., "z": 0.},
                 "fieldOfView": 65.}
        api = SimpleNamespace(
            playback=lambda: dict(pb), render=lambda: dict(state),
            playerlist=lambda: roster,
            set_playback=lambda **kw: pb.update(kw),
            close=lambda: None)

        def dead_scan(api_, player, **kw):
            raise ReplayConnectionError(CONNECTION_TEXT)

        def forbid(*a, **kw):
            raise AssertionError("must not record")

        backend = Backend(api, forbid, dead_scan, parse_players,
                          forbid, forbid)
        opts = {"scope": "scan", "confirmed_same_replay": True,
                "confirmed_exclusive": True, "approved": {}}
        with tempfile.TemporaryDirectory() as tmp:
            replay = Path(tmp) / "a.rofl"
            replay.write_bytes(b"fixture")
            with self.assertRaises(PlanError) as cm:
                collect_event_export(
                    {"replay": str(replay), "player_aliases": ["Player0"]},
                    opts, Path(tmp) / "events.json", backend=backend)
        self.assertIn("リプレイとの接続が切れました", str(cm.exception))
        self.assertIn(CONNECTION_TEXT, str(cm.exception))


class ScannerGentleStartTests(unittest.TestCase):
    """Settle wait + speed ramp instead of seek(0) + 8x at once."""

    class FakeAPI:
        def __init__(self, length, seeking_polls=0):
            self.length = length
            self.t = 0.0
            self.paused = True
            self.speed = 1.0
            self.seeking_polls = seeking_polls
            self.writes = []

        def playback(self):
            seeking = self.seeking_polls > 0
            if seeking:
                self.seeking_polls -= 1
            pb = {"time": self.t, "length": self.length,
                  "paused": self.paused, "speed": self.speed,
                  "seeking": seeking}
            if not self.paused:
                self.t += self.speed * 0.4
            return pb

        def set_playback(self, paused=None, speed=None):
            self.writes.append(("set_playback", self.t,
                                {"paused": paused, "speed": speed}))
            if paused is not None:
                self.paused = paused
            if speed is not None:
                self.speed = speed

        def seek(self, t, wait=6.0):
            self.writes.append(("seek", self.t, t))
            self.t = float(t)
            return self.t

        def events(self):
            return [{"EventID": 1, "EventName": "ChampionKill",
                     "EventTime": 30.0, "KillerName": "Alpha",
                     "VictimName": "Bravo", "Assisters": []}] \
                if self.t >= 30.0 else []

    def test_starts_at_2x_then_ramps_to_scan_speed(self):
        api = self.FakeAPI(LENGTH)
        result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                            event_mode="both")
        self.assertTrue(result.complete)
        unpauses = [w for w in api.writes
                    if w[0] == "set_playback" and w[2]["paused"] is False]
        self.assertEqual(unpauses[0][2]["speed"], 2.0,
                         "scan must not jump straight to 8x")
        speeds = [w[2]["speed"] for w in unpauses]
        self.assertIn(8.0, speeds, "must ramp up to scan speed")
        ramp = next(w for w in unpauses if w[2]["speed"] == 8.0)
        self.assertGreaterEqual(ramp[1], 10.0)
        # Still ends paused at 1x.
        self.assertTrue(api.paused)
        self.assertEqual(api.speed, 1.0)

    def test_waits_for_seeking_to_settle_before_seek0(self):
        api = self.FakeAPI(LENGTH, seeking_polls=3)
        result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                            event_mode="both")
        self.assertTrue(result.complete)
        self.assertEqual(api.seeking_polls, 0,
                         "settle wait must consume the seeking polls")
        first_seek = next(w for w in api.writes if w[0] == "seek")
        self.assertEqual(first_seek[2], 0.0)


class PartialResumeTests(unittest.TestCase):
    """Crash / stop mid-scan keeps collected events for resume."""

    class CrashAPI:
        """Advances like AdvancingAPI, dies after crash_at seconds."""

        def __init__(self, crash_at=None, length=LENGTH):
            self._length = length
            self._t = 0.0
            self.crash_at = crash_at

        def playback(self):
            if self.crash_at is not None and self._t >= self.crash_at:
                raise ReplayConnectionError(CONNECTION_TEXT)
            self._t = min(self._length, self._t + 30.0)
            return {"time": self._t, "length": self._length,
                    "paused": False, "seeking": False, "speed": 4.0}

        def set_playback(self, **kw):
            pass

        def seek(self, t, wait=6.0):
            self._t = float(t)
            return self._t

        def events(self):
            return [{"EventID": e["event_id"],
                     "EventName": "ChampionKill",
                     "EventTime": e["time"],
                     "KillerName": e["killer"],
                     "VictimName": e["victim"],
                     "Assisters": e["assisters"]}
                    for e in EVENTS if e["time"] <= self._t]

    def test_default_scan_speed_stays_8x(self):
        # Aimin's requirement: keep 8x and stabilise it (API load
        # reduction, gentle start, partial resume, saved reuse)
        # instead of lowering the speed.
        self.assertEqual(DEFAULT_SCAN_SPEED, 8.0)

    def test_crash_keeps_partial_and_resume_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "match123.scan-partial.json"
            with self.assertRaises(ReplayConnectionError):
                scan_kills(self.CrashAPI(crash_at=60.0), None,
                           poll=0.01, event_mode="both",
                           partial_path=partial)
            self.assertTrue(partial.exists(),
                            "collected events must survive the crash")
            saved = json.loads(partial.read_text(encoding="utf-8"))
            self.assertEqual(saved["length"], LENGTH)
            self.assertGreaterEqual(saved["last_time"], 60.0)
            self.assertEqual(
                [e["EventID"] for e in saved["events"]], [2, 5])

            result = scan_kills(self.CrashAPI(), None, poll=0.01,
                                event_mode="both",
                                partial_path=partial)
            self.assertTrue(result.complete)
            self.assertGreater(result.resumed_from, 0)
            self.assertEqual([e["event_id"] for e in result.events],
                             [2, 5, 9])
            self.assertFalse(partial.exists(),
                             "partial is deleted once complete")

    def test_partial_length_mismatch_starts_over(self):
        with tempfile.TemporaryDirectory() as tmp:
            partial = Path(tmp) / "match123.scan-partial.json"
            partial.write_text(json.dumps({
                "schema": "AC_MONTAGE_SCAN_PARTIAL_V1",
                "length": LENGTH + 30.0, "last_time": 60.0,
                "events": []}), encoding="utf-8")
            result = scan_kills(self.CrashAPI(), None, poll=0.01,
                                event_mode="both",
                                partial_path=partial)
            self.assertTrue(result.complete)
            self.assertEqual(result.resumed_from, 0.0)
            self.assertEqual([e["event_id"] for e in result.events],
                             [2, 5, 9])


class ApiLoadReductionTests(unittest.TestCase):
    """eventdata fetches are throttled; playback polls stay frequent."""

    def test_events_fetched_far_less_often_than_playback(self):
        class CountingAPI:
            def __init__(self):
                self.t = 0.0
                self.paused = True
                self.speed = 1.0
                self.playback_calls = 0
                self.events_calls = 0

            def playback(self):
                self.playback_calls += 1
                pb = {"time": self.t, "length": LENGTH,
                      "paused": self.paused, "speed": self.speed,
                      "seeking": False}
                if not self.paused:
                    self.t += self.speed * 0.5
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
                self.events_calls += 1
                return [{"EventID": e["event_id"],
                         "EventName": "ChampionKill",
                         "EventTime": e["time"],
                         "KillerName": e["killer"],
                         "VictimName": e["victim"],
                         "Assisters": e["assisters"]}
                        for e in EVENTS if e["time"] <= self.t]

        api = CountingAPI()
        result = scan_kills(api, None, scan_speed=8.0, poll=0.001,
                            event_mode="both")
        self.assertTrue(result.complete)
        self.assertEqual([e["event_id"] for e in result.events],
                         [2, 5, 9])
        # ~10 game-seconds between eventdata fetches over a 120s
        # match, versus a playback poll every 0.5 game-seconds.
        self.assertLessEqual(api.events_calls, 14)
        self.assertGreater(api.playback_calls, api.events_calls * 2)

    def test_connection_error_mentions_saved_partial_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            rofl = Path(tmp) / "match123.rofl"
            rofl.write_bytes(b"fixture")
            partial = Path(tmp) / "match123.scan-partial.json"
            partial.write_text("{}", encoding="utf-8")

            class DyingAPI(PartialResumeTests.CrashAPI):
                pass

            with self.assertRaises(PlanError) as cm:
                scan_match(DyingAPI(crash_at=30.0),
                           rofl_path=str(rofl))
            self.assertIn("リプレイとの接続が切れました",
                          str(cm.exception))
            self.assertIn("続きから集めます", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
