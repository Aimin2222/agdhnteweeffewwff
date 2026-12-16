"""fix96: 主人公キャラ選択 (10人) + critic timeout 対策。"""
import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import one_click, player_select, video_critic


def _dor_folder(root):
    folder = Path(root) / "2026-12-10 12_54"
    folder.mkdir(parents=True)
    total = {
        "playerList": {
            "ORDER": {f"Blue{i}#T{i}": f"ChampB{i}" for i in range(5)},
            "CHAOS": {f"Red{i}#T{i}": f"ChampR{i}" for i in range(5)},
        },
        "totalEvents": [
            {"EventID": 1, "EventName": "ChampionKill",
             "EventTime": 100.0, "KillerName": "Red0",
             "VictimName": "Blue0", "Assisters": []},
            {"EventID": 2, "EventName": "ChampionKill",
             "EventTime": 200.0, "KillerName": "Blue1",
             "VictimName": "Red0", "Assisters": []},
            {"EventID": 3, "EventName": "ChampionKill",
             "EventTime": 300.0, "KillerName": "Red0",
             "VictimName": "Blue2", "Assisters": []},
        ],
    }
    (folder / "TotalEvents.json").write_text(
        json.dumps(total), encoding="utf-8")
    clip = {"basicGameData": {
        "summonerName": "Red0#T0", "champion": "ChampR0",
        "matchId": 123}}
    (folder / "ClipEvents.json").write_text(
        json.dumps(clip), encoding="utf-8")
    return folder


class PlayerSelectTests(unittest.TestCase):
    def test_roster_ten_players_default_is_recorder(self):
        with tempfile.TemporaryDirectory() as d:
            folder = _dor_folder(d)
            players, default = player_select.roster_from_dor_input(
                str(folder))
            self.assertEqual(len(players), 10)
            self.assertEqual(default, "Red0#T0")
            red0 = [p for p in players if p["name"] == "Red0#T0"][0]
            self.assertEqual(red0["champion"], "ChampR0")
            self.assertEqual(red0["team"], "CHAOS")
            self.assertEqual(red0["kills"], 2)
            self.assertIn("ChampR0", player_select.player_label(red0))

    def test_roster_from_parent_dor_folder(self):
        with tempfile.TemporaryDirectory() as d:
            _dor_folder(d)
            players, default = player_select.roster_from_dor_input(d)
            self.assertEqual(len(players), 10)
            self.assertEqual(default, "Red0#T0")

    def test_filter_only_selected_kills_tag_insensitive(self):
        events = [
            {"type": "kill", "time": 100.0, "killer": "Red0",
             "victim": "Blue0"},
            {"type": "kill", "time": 200.0, "killer": "Blue1",
             "victim": "Red0"},
            {"type": "objective", "time": 250.0},
        ]
        kept, before, after = player_select.filter_events_for_player(
            events, "Red0#T0")
        self.assertEqual((before, after), (2, 1))
        self.assertEqual([e["time"] for e in kept], [100.0, 250.0])
        kept_all, _, _ = player_select.filter_events_for_player(
            events, None)
        self.assertEqual(len(kept_all), 3)

    def test_config_target_player_sanitized(self):
        self.assertIsNone(one_click.DEFAULT_CONFIG["target_player"])
        cfg = one_click._sanitize_cfg({"target_player": " Red0#T0 "})
        self.assertEqual(cfg["target_player"], "Red0#T0")
        cfg = one_click._sanitize_cfg({"target_player": 123})
        self.assertIsNone(cfg["target_player"])

    def test_ui_player_combo_source(self):
        src = (Path(__file__).resolve().parents[1]
               / "montage_studio" / "one_click_ui.py").read_text(
                   encoding="utf-8")
        self.assertIn("self.player_combo = QComboBox()", src)
        self.assertIn('"target_player": self._selected_player()', src)
        self.assertIn("class RosterWorker", src)


class CriticTimeoutFixTests(unittest.TestCase):
    def test_default_timeout_covers_cold_load(self):
        self.assertGreaterEqual(
            one_click.DEFAULT_CONFIG["vlm_timeout"], 90)

    def test_ask_vlm_keep_alive_param_default_unload(self):
        sig = inspect.signature(video_critic._ask_vlm)
        self.assertEqual(sig.parameters["keep_alive"].default, 0)

    def test_critic_round_unloads_after_round(self):
        plan = {"shots": [{"shot_id": "shot-001"}]}
        with mock.patch.object(
                video_critic, "extract_shot_frames",
                return_value=[("kill", "x.jpg")]), \
             mock.patch.object(
                video_critic, "evaluate_shot",
                return_value={"vividness": 5, "color_harmony": 5,
                              "motion_energy": 5}), \
             mock.patch.object(video_critic, "_unload_vlm") as unload:
            out, _changed = video_critic.critic_round(
                plan, "v.mp4", {"critic_enabled": True},
                Path("/tmp"), progress=lambda m: None)
        unload.assert_called_once()
        self.assertEqual(out["critic"]["evaluated"], 1)

    def test_multiangle_filmed_diag_replay_used(self):
        plan = {"sources": {"recording": "rec.mp4", "replay": None},
                "shots": [
                    {"shot_id": "shot-001", "filmed_3d": True,
                     "render_source": "clip.webm"},
                    {"shot_id": "shot-002"}]}
        with mock.patch.object(
                one_click, "_looks_like_video",
                side_effect=lambda p: bool(p)):
            _plan, diag = one_click.assign_render_sources(
                plan, "rec.mp4", {}, progress=lambda m: None)
        self.assertTrue(diag["replay_used"])
        self.assertEqual(diag["shot_sources"], ["3d", "recording"])


if __name__ == "__main__":
    unittest.main()
