"""Scanner end-of-replay handling (synthetic API only).

Regression for the real-machine crash where the LoL client exited
after production started: at 8x with 0.4s polling the playhead
advances ~3.2 game-seconds per poll, so the old "t >= length - 1.0"
check could jump straight past the end, and the old final
seek(length - 0.5) ran while still playing at 8x.  The scanner must
slow down near the end, pause before reaching it, and only seek
near the end while paused.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.scanner import scan_kills


def kill_event(eid, t):
    return {"EventID": eid, "EventName": "ChampionKill", "EventTime": t,
            "KillerName": "PlayerA", "VictimName": "PlayerB",
            "Assisters": []}


class FakeReplayAPI:
    """Playhead advances speed*poll_step per playback() poll.

    Records every write with the playhead position and paused state
    at call time.  ``crashed`` simulates the client exiting when the
    playhead reaches the end while still playing.
    """

    def __init__(self, length, events, poll_step=0.4):
        self.length = length
        self.all_events = events
        self.poll_step = poll_step
        self.t = 0.0
        self.paused = True
        self.speed = 1.0
        self.crashed = False
        self.writes = []  # (kind, t_at_call, paused_at_call, detail)

    def playback(self):
        pb = {"time": self.t, "length": self.length,
              "paused": self.paused, "speed": self.speed,
              "seeking": False}
        if not self.paused:
            self.t += self.speed * self.poll_step
            if self.t >= self.length:
                self.crashed = True
        return pb

    def set_playback(self, paused=None, speed=None):
        self.writes.append(("set_playback", self.t, self.paused,
                            {"paused": paused, "speed": speed}))
        if paused is not None:
            self.paused = paused
        if speed is not None:
            self.speed = speed

    def seek(self, t):
        self.writes.append(("seek", self.t, self.paused, t))
        self.t = t
        return t

    def events(self):
        return [e for e in self.all_events if e["EventTime"] <= self.t]


class ScannerEndPauseTests(unittest.TestCase):
    def test_pauses_before_end_and_never_seeks_while_playing(self):
        length = 30.0
        events = [kill_event(1, 5.0), kill_event(2, 20.0),
                  kill_event(3, length - 0.8)]  # final kill near end
        api = FakeReplayAPI(length, events)
        result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                            event_mode="both")
        self.assertTrue(result.complete)
        self.assertFalse(api.crashed,
                         "playhead reached the end while playing")
        # Final event near the end was collected.
        self.assertEqual([e["event_id"] for e in result.events], [1, 2, 3])
        # Every seek (start and final) happened while paused.
        seeks = [w for w in api.writes if w[0] == "seek"]
        self.assertTrue(seeks)
        for _kind, _t, paused_at_call, _target in seeks:
            self.assertTrue(paused_at_call,
                            "seek issued while playing")
        # Speed was reduced to 1x well before the end margin, and
        # never raised back to scan speed afterwards.
        slowdowns = [w for w in api.writes
                     if w[0] == "set_playback"
                     and w[3]["speed"] == 1.0 and w[3]["paused"] is False]
        self.assertTrue(slowdowns, "never slowed down near the end")
        first_slow_t = slowdowns[0][1]
        self.assertLess(first_slow_t, length - 1.5)
        after = api.writes[api.writes.index(slowdowns[0]):]
        self.assertFalse(
            any(w[0] == "set_playback" and (w[3]["speed"] or 0) > 1.0
                for w in after),
            "speed raised again after slowdown")
        # Pause was issued immediately before the final near-end seek.
        final_seek = seeks[-1]
        self.assertAlmostEqual(final_seek[3], length - 0.5)
        before_seek = api.writes[api.writes.index(final_seek) - 1]
        self.assertEqual(before_seek[0], "set_playback")
        self.assertIs(before_seek[3]["paused"], True)
        # Left paused at 1x.
        self.assertTrue(api.paused)
        self.assertEqual(api.speed, 1.0)

    def test_short_replay_starts_slow_and_completes(self):
        length = 8.0
        api = FakeReplayAPI(length, [kill_event(1, 7.4)])
        result = scan_kills(api, None, scan_speed=8.0, poll=0.01,
                            event_mode="both")
        self.assertTrue(result.complete)
        self.assertFalse(api.crashed)
        self.assertEqual([e["event_id"] for e in result.events], [1])
        self.assertFalse(
            any(w[0] == "set_playback" and (w[3]["speed"] or 0) > 1.0
                for w in api.writes),
            "short replay must not run at scan speed")


if __name__ == "__main__":
    unittest.main()
