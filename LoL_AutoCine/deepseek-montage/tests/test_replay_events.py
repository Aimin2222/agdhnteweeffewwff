# -*- coding: utf-8 -*-
"""キル0件抽出修正の新規単体テスト (合成データのみ)。"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from montage_studio import one_click
from montage_studio import replay_events as rev


class FakeApi:
    """Replay API の決め打ちモック。時間は playback 呼び出しごとに進む。"""

    def __init__(self, length=120.0, events=None, time=0.0,
                 paused=True, speed=1.0, seeking=False,
                 fail_playback=None, fail_events=None, step=1.0):
        self.length = float(length)
        self.all_events = list(events or [])
        self.time = float(time)
        self.paused = bool(paused)
        self.speed = float(speed)
        self.seeking = bool(seeking)
        self.fail_playback = fail_playback
        self.fail_events = fail_events
        self.step = float(step)
        self.playback_calls = 0
        self.paused_calls = []
        self.set_calls = []

    def playback(self):
        if self.fail_playback:
            raise rev.ReplayApiError(self.fail_playback, connection=True)
        self.playback_calls += 1
        if not self.paused:
            self.time = min(self.length,
                            self.time + self.speed * self.step)
        return {"time": self.time, "length": self.length,
                "paused": self.paused, "speed": self.speed,
                "seeking": self.seeking}

    def events(self):
        if self.fail_events:
            raise rev.ReplayApiError(self.fail_events, connection=True)
        return [dict(e) for e in self.all_events
                if float(e.get("EventTime", 1e9)) <= self.time + 1e-6]

    def set_playback(self, **kw):
        self.set_calls.append(dict(kw))
        if "paused" in kw:
            self.paused = bool(kw["paused"])
            if self.paused:
                self.paused_calls.append(self.time)
        if "speed" in kw:
            self.speed = float(kw["speed"])
        if "time" in kw:
            self.time = float(kw["time"])

    def seek(self, t, wait=6.0):
        self.time = max(0.0, float(t))
        return self.time


def _raw_kill(eid, t, killer, victim, assisters=None):
    return {"EventID": eid, "EventName": "ChampionKill",
            "EventTime": float(t), "KillerName": killer,
            "VictimName": victim,
            "Assisters": list(assisters or [])}


def _write_scan(path, length, events, complete=True,
                schema=rev.EXPORT_SCHEMA):
    data = {"schema": schema, "complete": complete,
            "length": float(length), "events": events,
            "identity": "OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED"}
    path.write_text(json.dumps(data, ensure_ascii=False),
                    encoding="utf-8")


class SavedScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.rofl = self.dir / "JP1-123456789.rofl"
        self.rofl.write_bytes(b"RIOT")

    def tearDown(self):
        self.tmp.cleanup()

    def test_saved_scan_valid_returns_names_and_times(self):
        saved = rev.saved_scan_path(self.rofl)
        _write_scan(saved, 100.0, [
            {"event_id": 2, "time": 12.5, "killer": "KillerA",
             "victim": "VictimB", "assisters": ["AssistC"]},
            {"event_id": 4, "time": 40.0, "killer": "KillerA",
             "victim": "VictimB", "assisters": []},
        ])
        api = FakeApi(fail_playback="connection refused")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertEqual(res["source"], "saved_scan")
        self.assertTrue(res["complete"])
        self.assertEqual(len(res["kills"]), 2)
        self.assertEqual(res["kills"][0]["victim"], "VictimB")
        self.assertEqual(res["kills"][0]["assisters"], ["AssistC"])
        self.assertEqual(res["length"], 100.0)
        self.assertTrue(any("照合なし" in w for w in res["warnings"]))

    def test_live_length_mismatch_rejects_saved_scan(self):
        saved = rev.saved_scan_path(self.rofl)
        _write_scan(saved, 100.0, [
            {"event_id": 2, "time": 12.5, "killer": "Old",
             "victim": "Mismatch", "assisters": []},
        ])
        api = FakeApi(length=200.0, time=200.0, paused=True, events=[
            _raw_kill(2, 150.0, "LiveKiller", "LiveVictim")])
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertEqual(res["source"], "replay_api_end")
        self.assertEqual(res["kills"][0]["victim"], "LiveVictim")
        self.assertTrue(any("一致しない" in w for w in res["warnings"]))

    def test_live_length_match_reuses_saved_scan(self):
        saved = rev.saved_scan_path(self.rofl)
        _write_scan(saved, 120.0, [
            {"event_id": 2, "time": 30.0, "killer": "SavedK",
             "victim": "SavedV", "assisters": []},
        ])
        api = FakeApi(length=120.0, time=1.0, paused=False, events=[])
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertEqual(res["source"], "saved_scan")
        self.assertEqual(res["kills"][0]["killer"], "SavedK")

    def test_corrupt_saved_scan_is_rejected_with_note(self):
        saved = rev.saved_scan_path(self.rofl)
        saved.write_text("{broken", encoding="utf-8")
        api = FakeApi(fail_playback="down")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertIsNone(res["source"])
        self.assertEqual(res["kills"], [])
        self.assertTrue(res["reason"])


class LiveApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rofl = Path(self.tmp.name) / "JP1-123456789.rofl"
        self.rofl.write_bytes(b"RIOT")

    def tearDown(self):
        self.tmp.cleanup()

    def test_eventdata_at_end_dedupes_and_keeps_victim(self):
        events = [
            _raw_kill(2, 100.0, "K1", "V1", ["A1"]),
            # 同じ内容が別EventIDで再返却された重複 (シーク再生戻し相当)
            _raw_kill(9, 100.3, "K1", "V1", ["A2"]),
            _raw_kill(4, 110.0, "K2", "V2"),
            {"EventID": 1, "EventName": "GameStart",
             "EventTime": 0.0},
        ]
        api = FakeApi(length=120.0, time=120.0, paused=True,
                      events=events)
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertEqual(res["source"], "replay_api_end")
        self.assertTrue(res["complete"])
        self.assertEqual(len(res["kills"]), 2)
        self.assertEqual(res["kills"][0]["victim"], "V1")
        self.assertEqual(res["kills"][0]["assisters"], ["A1", "A2"])
        self.assertEqual(res["kills"][1]["victim"], "V2")

    def test_mid_replay_scans_full_match_at_8x_and_keeps_pre_kill_data(self):
        events = [
            _raw_kill(2, 5.0, "K1", "V1"),
            _raw_kill(4, 25.0, "K2", "V2", ["A2"]),
        ]
        api = FakeApi(length=30.0, time=2.0, paused=False,
                      events=events, step=0.5)
        progress_calls = []
        logs = []
        with mock.patch.object(rev.time, "sleep", lambda _s: None):
            res = rev.collect_replay_events(
                self.rofl, api=api, dor_roots=[],
                progress=lambda p, t, l, k: progress_calls.append(
                    (p, t, l, k)),
                log=logs.append)
        self.assertEqual(res["source"], "replay_api_scan")
        self.assertTrue(res["complete"])
        self.assertEqual([k["victim"] for k in res["kills"]],
                         ["V1", "V2"])
        self.assertEqual(res["kills"][1]["assisters"], ["A2"])
        self.assertTrue(progress_calls)
        self.assertTrue(any("8倍速" in m for m in logs))
        # 8倍速へ上がっている & 最後は必ず一時停止
        speeds = [c.get("speed") for c in api.set_calls
                  if "speed" in c]
        self.assertIn(8.0, speeds)
        self.assertTrue(api.paused)

    def test_scan_interrupted_returns_partial_with_reason(self):
        api = FakeApi(length=30.0, time=1.0, paused=False,
                      events=[_raw_kill(2, 0.5, "K1", "V1")],
                      step=0.5)
        orig_set = api.set_playback

        def flaky_set(**kw):
            orig_set(**kw)
            if kw.get("speed") == 8.0:
                raise rev.ReplayApiError("connection lost",
                                         connection=True)
        api.set_playback = flaky_set
        with mock.patch.object(rev.time, "sleep", lambda _s: None):
            res = rev.collect_replay_events(
                self.rofl, api=api, dor_roots=[])
        self.assertEqual(res["source"], "replay_api_partial")
        self.assertFalse(res["complete"])
        self.assertTrue(res["reason"])
        self.assertTrue(any("止まり" in w or "止まった" in w
                            or "失敗" in w for w in res["warnings"]))

    def test_no_source_reports_concrete_reason(self):
        api = FakeApi(fail_playback="connection refused")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[])
        self.assertIsNone(res["source"])
        self.assertEqual(res["kills"], [])
        self.assertIn("127.0.0.1:2999", res["reason"])
        self.assertIn(".scan-events.json", res["reason"])


class DorJsonTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.rofl = self.base / "JP1-987654321.rofl"
        self.rofl.write_bytes(b"RIOT")
        self.dor = self.base / "DOR"
        self.match_dir = self.dor / "2026-12-15 16_09"
        self.match_dir.mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_match_detail_maps_participant_names_and_position(self):
        md = {
            "matchDetail": {
                "gameId": 987654321,
                "gameDuration": 120,
                "participantIdentities": [
                    {"participantId": 1,
                     "player": {"summonerName": "Alice"}},
                    {"participantId": 2,
                     "player": {"summonerName": "",
                                "gameName": "Bob"}},
                    {"participantId": 3,
                     "player": {"gameName": "Carol"}},
                ],
            },
            "matchTimeline": {"frames": [
                {"timestamp": 0, "events": []},
                {"timestamp": 10000, "events": [
                    {"type": "CHAMPION_KILL", "timestamp": 12500,
                     "killerId": 1, "victimId": 2,
                     "assistingParticipantIds": [3],
                     "position": {"x": 100, "y": 200}}]},
            ]},
        }
        (self.match_dir / "matchDetail.json").write_text(
            json.dumps(md, ensure_ascii=False), encoding="utf-8")
        api = FakeApi(fail_playback="down")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[self.dor])
        self.assertEqual(res["source"], "dor_json_matchdetail")
        self.assertEqual(len(res["kills"]), 1)
        k = res["kills"][0]
        self.assertEqual(k["time"], 12.5)
        self.assertEqual(k["killer"], "Alice")
        self.assertEqual(k["victim"], "Bob")
        self.assertEqual(k["assisters"], ["Carol"])
        self.assertEqual(k["position"], {"x": 100, "y": 200})

    def test_total_events_requires_clip_match_id(self):
        clip = {"basicGameData": {"matchId": 987654321,
                                  "gameDuration": 90}}
        total = {"totalEvents": [
            {"EventID": 1, "EventName": "GameStart",
             "EventTime": 0.0},
            {"EventID": 2, "EventName": "ChampionKill",
             "EventTime": 30.0, "KillerName": "K",
             "VictimName": "V", "Assisters": ["A"]},
        ]}
        (self.match_dir / "ClipEvents.json").write_text(
            json.dumps(clip), encoding="utf-8")
        (self.match_dir / "TotalEvents.json").write_text(
            json.dumps(total), encoding="utf-8")
        api = FakeApi(fail_playback="down")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[self.dor])
        self.assertEqual(res["source"], "dor_json_total_events")
        self.assertEqual(res["kills"][0]["victim"], "V")
        self.assertEqual(res["kills"][0]["assisters"], ["A"])

    def test_total_events_with_different_match_id_is_not_used(self):
        clip = {"basicGameData": {"matchId": 111111111}}
        total = {"totalEvents": [
            {"EventID": 2, "EventName": "ChampionKill",
             "EventTime": 30.0, "KillerName": "K",
             "VictimName": "V", "Assisters": []},
        ]}
        (self.match_dir / "ClipEvents.json").write_text(
            json.dumps(clip), encoding="utf-8")
        (self.match_dir / "TotalEvents.json").write_text(
            json.dumps(total), encoding="utf-8")
        api = FakeApi(fail_playback="down")
        res = rev.collect_replay_events(
            self.rofl, api=api, dor_roots=[self.dor])
        self.assertIsNone(res["source"])
        self.assertEqual(res["kills"], [])


class OneClickIntegrationTests(unittest.TestCase):
    def test_timeline_events_keep_killer_victim_and_exclude_objectives(self):
        events = one_click.extract_replay_events(timeline_json={
            "frames": [{"events": [
                {"type": "CHAMPION_KILL", "timestamp": 123000,
                 "killer": "K", "victim": "V",
                 "assistingParticipantIds": ["A"],
                 "position": {"x": 1, "y": 2}},
                {"type": "ELITE_MONSTER_KILL", "timestamp": 125000,
                 "killer": "X", "victim": "Dragon"},
                {"type": "SKILL_LEVEL_UP", "timestamp": 121000},
            ]}]})
        kills = [e for e in events if e["type"] == "kill"]
        self.assertEqual(len(kills), 1)
        self.assertEqual(kills[0]["killer"], "K")
        self.assertEqual(kills[0]["victim"], "V")
        self.assertEqual(kills[0]["assists"], ["A"])
        self.assertTrue(kills[0]["skillshot"])

    def test_extract_replay_events_fills_diagnostics_for_rofl_saved_scan(self):
        with tempfile.TemporaryDirectory() as td:
            rofl = Path(td) / "JP1-123456789.rofl"
            rofl.write_bytes(b"RIOT")
            _write_scan(rev.saved_scan_path(rofl), 90.0, [
                {"event_id": 2, "time": 20.0, "killer": "Me",
                 "victim": "Enemy", "assisters": []},
                {"event_id": 4, "time": 50.0, "killer": "Me",
                 "victim": "Enemy2", "assisters": []},
            ])
            diag = {}
            with mock.patch.object(
                    rev, "ReplayClient",
                    lambda *a, **k: FakeApi(
                        fail_playback="connection refused")), \
                 mock.patch.object(rev, "_dor_roots",
                                   lambda *a, **k: []):
                events = one_click.extract_replay_events(
                    str(rofl), diagnostics=diag)
            kills = [e for e in events if e["type"] == "kill"]
            self.assertEqual(len(kills), 2)
            self.assertEqual(diag["source"], "saved_scan")
            self.assertTrue(diag["complete"])
            self.assertEqual(kills[0]["victim"], "Enemy")

    def test_plan_shots_keeps_pre_kill_4s_and_victim(self):
        cfg = one_click._sanitize_cfg({})
        seg = {"start": 0.0, "end": 25.0, "duration": 25.0,
               "bpm": 120.0, "beats_in": [0.5 * i for i in range(50)],
               "downbeats_in": [0.0, 2.0, 4.0], "climax_t": 20.0,
               "energy_curve": [0.5] * 60}
        events = [{"time": 12.0, "type": "kill", "killer": "Me",
                   "victim": "VictimX", "assists": [],
                   "position": None, "multi_kill_count": 1,
                   "skillshot": False}]
        plan = one_click.plan_shots(events, seg, cfg)
        self.assertTrue(plan["shots"])
        shot = plan["shots"][0]
        self.assertLessEqual(shot["start"], 12.0 - 4.0)
        self.assertEqual(shot["kill_time"], 12.0)
        self.assertEqual(shot["events"][0]["victim"], "VictimX")
        self.assertGreaterEqual(cfg["pre_kill_seconds"], 4.0)

    def test_pipeline_logs_reason_when_no_events(self):
        # extract_replay_events が空 + 理由を返す場合にログへ出ることを確認。
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            rofl = base / "JP1-123456789.rofl"
            rofl.write_bytes(b"RIOT")
            music = base / "m.mp3"
            music.write_bytes(b"")
            out = base / "out.mp4"
            logs = []

            def fake_analyze(_path):
                return {"bpm": 120.0, "beats": [1.0, 2.0, 3.0, 4.0],
                        "downbeats": [1.0], "energy_curve": [0.5],
                        "duration": 30.0, "engine": "test"}

            def fake_extract(_replay, diagnostics=None, progress=None,
                             log=None):
                if isinstance(diagnostics, dict):
                    diagnostics.update({
                        "source": None,
                        "reason": "テスト用: リプレイAPIに接続できません",
                        "warnings": ["テスト警告"],
                        "attempts": ["replay_api"], "length": None,
                        "complete": False})
                return []

            def fake_render(shot_plan, source_video, audio_file,
                            out_mp4, cfg, progress=print):
                Path(out_mp4).write_bytes(b"mp4")
                return out_mp4

            with mock.patch.object(one_click, "_adapt_for_short_music",
                                   lambda a, c, p: (c, {})), \
                 mock.patch.object(one_click, "analyze_music",
                                   fake_analyze), \
                 mock.patch.object(one_click, "extract_replay_events",
                                   fake_extract), \
                 mock.patch("montage_studio.ai_director."
                            "apply_ai_director",
                            lambda plan, cfg, p: plan), \
                 mock.patch.object(one_click, "solve_camera_for_shots",
                                   lambda plan, cfg: plan), \
                 mock.patch.object(one_click, "render_final_mp4",
                                   fake_render), \
                 mock.patch.object(one_click.shutil, "which",
                                   lambda name: "ffmpeg"):
                result = one_click.one_click_pipeline(
                    replay_path=str(rofl), audio_file=str(music),
                    out_mp4=str(out), config={}, progress=logs.append)
            text = "\n".join(str(x) for x in logs)
            self.assertIn("テスト用: リプレイAPIに接続できません", text)
            self.assertIn("テスト警告", text)
            self.assertIn("フォールバック", text)
            self.assertEqual(len(result["shots"]), 1)
            self.assertEqual(result["replay_events"]["source"], None)


if __name__ == "__main__":
    unittest.main()
