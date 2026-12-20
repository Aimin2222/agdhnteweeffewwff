"""fix125: skill-cast timing in replay_events.

Investigation (2026-12-20): no SKILL_CAST-like event was
observed in code (0 hits), E:\\lol scan caches (4 files /
227 normalized kill rows, no EventName), dor.gg
TotalEvents.json (5 files / 474 events / 15 names, none
cast-like), or logs (2 app + 9 montage, 0 hits). The cast
rows below are therefore HYPOTHETICAL future eventdata used
only to prove the defensive parser; they do not assert
that such an event exists. The live behaviour today is the
labelled kill-minus-1.5s approximation.
"""
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from montage_studio import replay_events as rev


def _cast(eid, t, name="SKILL_CAST", killer=None):
    row = {"EventID": eid, "EventName": name, "EventTime": t}
    if killer is not None:
        row["KillerName"] = killer
    return row


class TestParseSkillCastEvents(unittest.TestCase):
    def test_hypothetical_cast_names_parsed_sorted(self):
        rows = [_cast(3, 30.0, "spell_cast"),
                _cast(1, 10.0),
                _cast(2, 20.0, "AbilityCast", killer="Ahri")]
        out = rev.parse_skill_cast_events(rows)
        self.assertEqual([c["time"] for c in out],
                         [10.0, 20.0, 30.0])
        self.assertEqual(out[1]["actor"], "Ahri")
        self.assertIsNone(out[0]["actor"])
        self.assertEqual(out[0]["event_name"], "SKILL_CAST")

    def test_non_cast_names_excluded(self):
        rows = [_cast(1, 10.0, "SKILL_LEVEL_UP"),
                _cast(2, 11.0, "ChampionKill"),
                _cast(3, 12.0, "DragonKill"),
                _cast(4, 13.0, "GameStart")]
        self.assertEqual(rev.parse_skill_cast_events(rows), [])

    def test_dedupe_and_invalid_rows_skipped(self):
        rows = [_cast(1, 10.0), _cast(1, 10.0),
                {"EventName": "SKILL_CAST", "EventTime": -1.0},
                {"EventName": "SKILL_CAST", "EventTime": "x"},
                {"EventID": -2, "EventName": "SKILL_CAST",
                 "EventTime": 12.0},
                "not-a-dict", None]
        out = rev.parse_skill_cast_events(rows)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["time"], 10.0)

    def test_length_filter(self):
        rows = [_cast(1, 10.0), _cast(2, 5000.0)]
        out = rev.parse_skill_cast_events(rows, length=2000.0)
        self.assertEqual([c["time"] for c in out], [10.0])
        self.assertEqual(
            rev.parse_skill_cast_events(rows, length=0), [])


class TestApproxSkillCastTime(unittest.TestCase):
    def test_default_lead_1p5(self):
        self.assertEqual(rev.SKILL_CAST_APPROX_LEAD_S, 1.5)
        self.assertEqual(rev.approx_skill_cast_time(100.0), 98.5)

    def test_clamped_at_zero(self):
        self.assertEqual(rev.approx_skill_cast_time(1.0), 0.0)
        self.assertEqual(rev.approx_skill_cast_time(0.0), 0.0)

    def test_invalid_inputs_raise(self):
        for bad in (-1.0, float("nan"), "100", None, True):
            with self.assertRaises(ValueError):
                rev.approx_skill_cast_time(bad)
        with self.assertRaises(ValueError):
            rev.approx_skill_cast_time(100.0, lead_s=-0.5)


class TestSkillCastTimeForKill(unittest.TestCase):
    def test_no_events_falls_back_to_labelled_approx(self):
        out = rev.skill_cast_time_for_kill(100.0, [])
        self.assertEqual(out["time"], 98.5)
        self.assertEqual(out["source"],
                         "approx_kill_minus_1.5s")
        self.assertEqual(out["lead_s"], 1.5)
        self.assertIsNone(out["event_name"])

    def test_real_cast_event_wins_latest_in_window(self):
        rows = [_cast(1, 97.0), _cast(2, 99.2), _cast(3, 80.0)]
        out = rev.skill_cast_time_for_kill(100.0, rows)
        self.assertEqual(out["source"], "event")
        self.assertEqual(out["time"], 99.2)
        self.assertAlmostEqual(out["lead_s"], 0.8)

    def test_cast_after_kill_or_too_old_is_approx(self):
        rows = [_cast(1, 100.5), _cast(2, 90.0)]
        out = rev.skill_cast_time_for_kill(100.0, rows)
        self.assertEqual(out["source"],
                         "approx_kill_minus_1.5s")
        self.assertEqual(out["time"], 98.5)

    def test_actor_mismatch_skipped_unknown_actor_ok(self):
        rows = [_cast(1, 99.5, killer="Enemy"),
                _cast(2, 98.0)]
        out = rev.skill_cast_time_for_kill(
            100.0, rows, killer_name="Ahri")
        self.assertEqual(out["source"], "event")
        self.assertEqual(out["time"], 98.0)
        out2 = rev.skill_cast_time_for_kill(
            100.0, [_cast(1, 99.5, killer="ahri")],
            killer_name="Ahri")
        self.assertEqual(out2["time"], 99.5)

    def test_preparsed_skill_casts_accepted(self):
        casts = rev.parse_skill_cast_events([_cast(7, 49.0)])
        out = rev.skill_cast_time_for_kill(
            50.0, skill_casts=casts)
        self.assertEqual(out["source"], "event")
        self.assertEqual(out["event_id"], 7)


class TestExistingBehaviourUnchanged(unittest.TestCase):
    def test_normalize_raw_events_old_shape(self):
        rows = [
            {"EventID": 1, "EventName": "ChampionKill",
             "EventTime": 100.0, "KillerName": "Ahri",
             "VictimName": "Yasuo", "Assisters": []},
            {"EventID": 2, "EventName": "SKILL_LEVEL_UP",
             "EventTime": 90.0},
            _cast(3, 98.5),
        ]
        out = rev._normalize_raw_events(rows)
        self.assertEqual(sorted(out.keys()),
                         ["kills", "objectives", "skills"])
        self.assertEqual(len(out["kills"]), 1)
        # level-up still the only "skills" entry; a cast row
        # does not pollute the old skills list
        self.assertEqual(out["skills"], [90.0])

    def test_record_offset_8p3ms_untouched(self):
        # read-only guard: fix124 measured default stays
        src = (pathlib.Path(__file__).resolve().parents[1]
               / "montage_studio" / "replay_film.py"
               ).read_text(encoding="utf-8")
        self.assertIn("DEFAULT_RECORD_OFFSET_S = 0.0083", src)


if __name__ == "__main__":
    unittest.main()
