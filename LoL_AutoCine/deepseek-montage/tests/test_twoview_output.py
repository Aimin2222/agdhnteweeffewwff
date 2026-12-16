# -*- coding: utf-8 -*-
"""Two-view (replayonly + multiangle) output and DOR folder tests.

All tests use synthetic files, mocks, or in-memory data.
No ffmpeg, Ollama, or real recordings are touched.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from montage_studio import ai_director
from montage_studio import camera_presets
from montage_studio import killscene
from montage_studio import one_click
from montage_studio import video_critic


def _shot(sid="shot-001", start=101.0, end=106.2, anchor=105.0,
          out_start=0.0, **kw):
    base = {
        "shot_id": sid,
        "start": start,
        "end": end,
        "anchor_time": anchor,
        "kill_time": anchor,
        "output_start": out_start,
        "output_end": out_start + (end - start),
        "is_finale": False,
        "skillshot": False,
        "multi_kill": False,
        "multi_kill_count": 1,
        "ai_tier": "medium",
        "events": [{"time": anchor, "type": "kill",
                    "victim": "V1", "skillshot": False}],
    }
    base.update(kw)
    return base


def _clip_event(event_type, **kw):
    data = {"eventType": event_type}
    data.update(kw)
    return {"clipData": data}


def _make_dor_folder(base, *, clip_name="DOR test clip.mp4",
                     full_name="full.mp4", rec_offset=100.0,
                     meta_start=1_000_000_000_000):
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    (base / full_name).write_bytes(b"full")
    (base / clip_name).write_bytes(b"clip")
    (base / "ClipEvents.json").write_text(json.dumps({
        clip_name: _clip_event(
            "Kill", recOffsetSec=rec_offset, clipEndTime=120.0),
        full_name: _clip_event("Full", clipEndTime=200.0),
    }, ensure_ascii=False), encoding="utf-8")
    (base / "ReplayOffsets.json").write_text(json.dumps({
        clip_name: {
            "offsetSec": rec_offset - 1.068,
            "v0Ns": meta_start + int(rec_offset * 1e9),
        },
    }), encoding="utf-8")
    (base / "TotalEvents.json").write_text(json.dumps({
        "totalEvents": [
            {"EventID": 1, "EventName": "ChampionKill",
             "EventTime": 105.0, "KillerName": "Me", "VictimName": "V1"},
        ],
    }, ensure_ascii=False), encoding="utf-8")
    ds = base / "dataset"
    ds.mkdir(exist_ok=True)
    (ds / (Path(full_name).stem + ".meta.json")).write_text(json.dumps({
        "id": Path(full_name).stem,
        "video_start_ts_ns": meta_start,
        "fps": 60,
    }), encoding="utf-8")
    return base


def _fake_analyze(_path):
    return {"bpm": 120.0, "beats": [1.0, 2.0, 3.0, 4.0],
            "downbeats": [1.0], "energy_curve": [0.5],
            "duration": 30.0, "engine": "test"}


class _DualRunMixin:
    def _run_dual(self, td, *, out_name="montage.mp4", replay=True,
                  recording=True, config=None, render_fail=None,
                  critic_eval=1, record_dir=False):
        td = Path(td)
        music = td / "m.mp3"
        music.write_bytes(b"")
        replay_path = None
        recording_path = None
        if replay:
            replay_path = td / "replay.mp4"
            replay_path.write_bytes(b"replay")
        if recording:
            if record_dir:
                folder = td / "DOR folder"
                folder.mkdir(exist_ok=True)
                recording_path = folder
                (folder / "2026-01-01 00-00-00.mp4").write_bytes(b"full")
            else:
                recording_path = td / "rec.mp4"
                recording_path.write_bytes(b"rec")
        out = td / out_name
        shots = [
            _shot("shot-001", 101.0, 106.2, 105.0, out_start=0.0),
            _shot("shot-002", 135.0, 140.2, 138.0, out_start=5.2,
                  multi_kill=True, multi_kill_count=2,
                  events=[{"time": 138.0, "type": "kill",
                           "victim": "V2", "skillshot": False}]),
        ]
        logs = []
        render_calls = []
        ai_calls = []
        progress_calls = []

        def fake_extract(_replay, diagnostics=None, progress=None, log=None):
            if isinstance(diagnostics, dict):
                diagnostics.update({
                    "source": "test_replay", "reason": None,
                    "warnings": [], "complete": True, "kills": 1})
            return [{"time": 105.0, "type": "kill", "killer": "Me",
                     "victim": "V1", "assists": [], "position": None,
                     "multi_kill_count": 1, "skillshot": False}]

        def fake_plan(_events, _segment, _cfg):
            return {
                "shots": copy.deepcopy(shots),
                "music": {"bpm": 120.0, "beats": [1.0, 2.0, 4.0],
                          "downbeats": [0.0], "energy_curve": [0.5],
                          "climax_t": 1.0},
            }

        def fake_map(plan, source, cfg, events=None, progress=print,
                     replay_present=False):
            progress(f"  [MAPPING] source={source} replay={replay_present}")
            return plan, {"mode": "test", "mapped": [],
                          "warnings": [], "source": str(source)}

        def fake_ai(plan, cfg, progress=print):
            ai_calls.append({"replayonly": bool(cfg.get("replayonly_mode")),
                             "shots": len(plan.get("shots") or [])})
            plan["ai_director"] = {
                "enabled": True, "model": "qwen3:4b",
                "applied_fields": 1, "error": "",
            }
            return plan

        def fake_render(plan, source, audio, target, cfg, progress=print):
            render_calls.append({
                "replayonly": bool(cfg.get("replayonly_mode")),
                "target": str(target),
                "plan": copy.deepcopy(plan),
                "source": str(source),
            })
            if render_fail == "replayonly" and cfg.get("replayonly_mode"):
                raise RuntimeError("replayonly boom")
            if render_fail == "multiangle" and not cfg.get("replayonly_mode"):
                raise RuntimeError("multiangle boom")
            Path(target).write_bytes(b"mp4")
            plan["critic"] = {
                "enabled": True,
                "model": cfg.get("vlm_model", "qwen3-vl:4b"),
                "evaluated": critic_eval,
                "changed": 0,
                "rerender": False,
                "error": "" if critic_eval else "no_evaluations",
                "evaluations": {},
            }
            return str(target)

        with mock.patch.object(one_click, "_adapt_for_short_music",
                               lambda a, c, p: (c, {})), \
             mock.patch.object(one_click, "analyze_music", _fake_analyze), \
             mock.patch.object(one_click, "extract_replay_events",
                               fake_extract), \
             mock.patch.object(one_click, "plan_shots", fake_plan), \
             mock.patch.object(one_click, "apply_kill_mapping", fake_map), \
             mock.patch("montage_studio.ai_director.apply_ai_director",
                        fake_ai), \
             mock.patch.object(one_click, "render_final_mp4", fake_render), \
             mock.patch.object(one_click, "_probe_video_info",
                               lambda *_a, **_k: {
                                   "duration": 300.0, "width": 1920,
                                   "height": 1080, "fps": 60.0,
                                   "audio": None}), \
             mock.patch.object(one_click.shutil, "which",
                               lambda name: "ffmpeg"):
            result = one_click.one_click_pipeline(
                replay_path=str(replay_path) if replay_path else None,
                recording_path=(str(recording_path)
                                if recording_path else None),
                audio_file=str(music),
                out_mp4=str(out),
                config=config or {},
                progress=logs.append)
        return result, logs, render_calls, ai_calls


class TwoViewOutputTest(_DualRunMixin, unittest.TestCase):
    # --- a. two-view filenames / routing --------------------------------
    def test_a_dual_outputs_and_replayonly_purity(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, calls, ai_calls = self._run_dual(td)
            td = Path(td)
            self.assertEqual(set(result["outputs"].keys()),
                             {"replayonly", "multiangle"})
            self.assertEqual(Path(result["outputs"]["replayonly"]).name,
                             "montage_replayonly.mp4")
            self.assertEqual(Path(result["outputs"]["multiangle"]).name,
                             "montage_multiangle.mp4")
            self.assertTrue((td / "montage_replayonly.mp4").is_file())
            self.assertTrue((td / "montage_multiangle.mp4").is_file())
            # replayonly: all shots are 3D replay, recording path absent.
            ro = result["versions"]["replayonly"]
            self.assertFalse(ro["render_sources"]["recording_used"])
            self.assertTrue(ro["render_sources"]["replay_used"])
            for shot in ro["shots"]:
                self.assertEqual(shot["source_kind"], "3d")
                self.assertEqual(Path(shot["render_source"]).name,
                                 "replay.mp4")
            self.assertNotIn("rec.mp4",
                             json.dumps(ro["render_sources"]))
            # multiangle: recording for normal shot, replay for multi-kill.
            ma = result["versions"]["multiangle"]
            self.assertTrue(ma["render_sources"]["recording_used"])
            self.assertTrue(ma["render_sources"]["replay_used"])
            kinds = [s["source_kind"] for s in ma["shots"]]
            self.assertIn("recording", kinds)
            self.assertIn("3d", kinds)
            self.assertEqual(ma["render_sources"]["recording_original_size"],
                             True)
            # One AI call per version on the shared base plan.
            self.assertEqual(
                sorted(c["replayonly"] for c in ai_calls), [False, True])
            text = "\n".join(logs)
            self.assertIn("[TWOVIEW]", text)
            self.assertIn("[replayonly]", text)
            self.assertIn("[multiangle]", text)

    def test_a_no_overwrite_auto_numbering(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / "montage_replayonly.mp4").write_bytes(b"old-ro")
            (td / "montage_multiangle.mp4").write_bytes(b"old-ma")
            result, _logs, _calls, _ai = self._run_dual(td)
            self.assertEqual(Path(result["outputs"]["replayonly"]).name,
                             "montage_2_replayonly.mp4")
            self.assertEqual(Path(result["outputs"]["multiangle"]).name,
                             "montage_2_multiangle.mp4")
            self.assertEqual((td / "montage_replayonly.mp4").read_bytes(),
                             b"old-ro")
            self.assertEqual((td / "montage_multiangle.mp4").read_bytes(),
                             b"old-ma")

    def test_a_one_side_failure_still_outputs_other_and_reports(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, _calls, _ai = self._run_dual(
                td, render_fail="replayonly")
            self.assertIn("multiangle", result["outputs"])
            self.assertNotIn("replayonly", result["outputs"])
            self.assertIn("replayonly", result["errors"])
            self.assertIn("replayonly boom", result["errors"]["replayonly"])
            self.assertTrue(any("失敗" in line for line in logs))

    def test_a_skipped_version_has_concrete_reason(self):
        # Recording only: multiangle is produced, replayonly is skipped
        # with an explicit reason in logs and result.
        with tempfile.TemporaryDirectory() as td:
            result, logs, calls, _ai = self._run_dual(
                td, replay=False, recording=True)
            self.assertEqual(set(result["outputs"].keys()), {"multiangle"})
            self.assertIn("replayonly", result["skipped_versions"])
            self.assertIn("リプレイ", result["skipped_versions"]["replayonly"])
            self.assertTrue(any("リプレイだけ版" in line
                                or "replayonly" in line for line in logs))
            self.assertTrue(all(c["replayonly"] is False for c in calls))

    def test_a_replay_video_only_skips_multiangle_with_reason(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, calls, _ai = self._run_dual(
                td, replay=True, recording=False)
            self.assertEqual(set(result["outputs"].keys()), {"replayonly"})
            self.assertIn("multiangle", result["skipped_versions"])
            self.assertIn("録画素材", result["skipped_versions"]["multiangle"])
            self.assertTrue(all(c["replayonly"] is True for c in calls))

    # --- b. DOR folder vs mp4-in-folder --------------------------------
    def test_b_folder_and_mp4_both_load_whole_folder(self):
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            ctx_dir = killscene.load_dor_context(str(folder))
            ctx_mp4 = killscene.load_dor_context(
                str(folder / "DOR test clip.mp4"))
            for ctx in (ctx_dir, ctx_mp4):
                self.assertEqual(ctx["kind"], "dor")
                self.assertEqual(ctx["folder"], str(folder))
                self.assertEqual(ctx["full"]["name"], "full.mp4")
                self.assertIn("dor test clip.mp4", ctx["clips"])
                self.assertEqual(len(ctx["events"]), 1)
                self.assertEqual(ctx["json_status"]["ClipEvents.json"], "ok")
            resolved_dir, rctx_dir = killscene.resolve_recording_input(
                str(folder))
            resolved_mp4, rctx_mp4 = killscene.resolve_recording_input(
                str(folder / "DOR test clip.mp4"))
            self.assertEqual(Path(resolved_dir).name, "full.mp4")
            self.assertEqual(Path(resolved_mp4).name, "DOR test clip.mp4")
            self.assertEqual(rctx_dir["kind"], "dor")
            self.assertEqual(rctx_mp4["kind"], "dor")

    def test_b_long_dor_clip_uses_clip_end_minus_duration(self):
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td, rec_offset=100.0)
            # clipEndTime=120, declared window=20s; real clip is 33.8s.
            def fake_probe(path):
                name = Path(str(path)).name.lower()
                if "clip" in name:
                    return {"duration": 33.8, "width": 1920,
                            "height": 1080, "fps": 60.0}
                return {"duration": 300.0, "width": 1920,
                        "height": 1080, "fps": 60.0}
            ctx = killscene.load_dor_context(str(folder),
                                             probe_fn=fake_probe)
            clip = ctx["clips"]["dor test clip.mp4"]
            self.assertEqual(clip["offset_basis"],
                             "clip_end_minus_duration")
            self.assertAlmostEqual(clip["start_offset"], 120.0 - 33.8,
                                   places=3)
            self.assertTrue(clip["duration_mismatch"])
            self.assertTrue(any("clip_end_minus_duration" in w
                                for w in ctx["warnings"]))
            # apply_kill_mapping wires the same probe through: the shot is
            # mapped against the corrected clip start (120 - 33.8 = 86.2).
            cfg = one_click._sanitize_cfg({})
            plan = {"shots": [_shot("shot-001", 101.0, 106.2, 105.0)]}
            logs = []
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=fake_probe):
                out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "DOR test clip.mp4"), cfg,
                    events=[], progress=logs.append)
            shot = out["shots"][0]
            self.assertEqual(diag["mode"], "dor_folder")
            self.assertTrue(shot["render_source"].endswith(
                "DOR test clip.mp4"))
            self.assertAlmostEqual(shot["source_offset"], 86.2, places=3)
            self.assertAlmostEqual(
                shot["source_mapping"]["source_anchor"], 18.8, places=2)
            self.assertTrue(any("clip_end_minus_duration" in line
                                for line in logs))

    def test_b_pipeline_accepts_folder_as_recording(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, _calls, _ai = self._run_dual(
                td, replay=False, recording=True, record_dir=True)
            self.assertIn("multiangle", result["outputs"])
            text = "\n".join(logs)
            self.assertIn("フォルダー全体を読み込み", text)
            self.assertIn("[MAPPING]", text)

    # --- c. JSON present / missing / corrupt --------------------------
    def test_c_dor_json_present(self):
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            ctx = killscene.load_dor_context(str(folder))
            self.assertEqual(ctx["kind"], "dor")
            self.assertFalse(any("フォールバック" in w
                                 for w in ctx["warnings"]))
            self.assertEqual(ctx["json_status"]["TotalEvents.json"], "ok")

    def test_c_dor_json_missing_falls_back_with_reason(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "nojson"
            folder.mkdir()
            (folder / "plain.mp4").write_bytes(b"video")
            ctx = killscene.load_dor_context(str(folder / "plain.mp4"))
            self.assertEqual(ctx["kind"], "plain")
            self.assertTrue(any("見つかりません" in w
                                for w in ctx["warnings"]))
            self.assertIn("フォールバック", ctx["reason"])
            logs = []
            cfg = one_click._sanitize_cfg({})
            plan = {"shots": [_shot("shot-001", 101.0, 106.2, 105.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   lambda *_a, **_k: {
                                       "duration": 300.0, "width": 1920,
                                       "height": 1080, "fps": 60.0,
                                       "audio": None}):
                _out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "plain.mp4"), cfg,
                    events=[], progress=logs.append)
            self.assertEqual(diag["mode"], "recording(offset=0)")
            text = "\n".join(logs)
            self.assertIn("従来経路へフォールバック理由", text)
            self.assertIn("見つかりません", text)

    def test_c_dor_json_corrupt_falls_back_with_reason(self):
        with tempfile.TemporaryDirectory() as td:
            folder = Path(td) / "broken"
            folder.mkdir()
            (folder / "plain.mp4").write_bytes(b"video")
            (folder / "ClipEvents.json").write_text("{broken",
                                                    encoding="utf-8")
            (folder / "TotalEvents.json").write_text("not json",
                                                     encoding="utf-8")
            ctx = killscene.load_dor_context(str(folder))
            self.assertEqual(ctx["kind"], "plain")
            self.assertEqual(ctx["json_status"]["ClipEvents.json"], "corrupt")
            self.assertTrue(any("壊れている" in w or "corrupt" in w
                                for w in ctx["warnings"]))
            self.assertIn("フォールバック", ctx["reason"])
            logs = []
            cfg = one_click._sanitize_cfg({})
            plan = {"shots": [_shot("shot-001", 101.0, 106.2, 105.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   lambda *_a, **_k: {
                                       "duration": 300.0, "width": 1920,
                                       "height": 1080, "fps": 60.0,
                                       "audio": None}):
                _out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "plain.mp4"), cfg,
                    events=[], progress=logs.append)
            self.assertEqual(diag["mode"], "recording(offset=0)")
            text = "\n".join(logs)
            self.assertIn("壊れている", text)
            self.assertIn("フォールバック", text)
            self.assertIn("従来経路へフォールバック理由", text)


class CameraVarietyTest(unittest.TestCase):
    # --- d. per-shot varied presets + speed caps ----------------------
    def test_d_rule_presets_vary_and_stay_within_caps(self):
        plan = {"shots": [
            _shot("s1", 100.0, 106.2, 104.0, out_start=0.0),
            _shot("s2", 120.0, 126.2, 124.0, out_start=6.2,
                  skillshot=True,
                  events=[{"time": 124.0, "type": "kill",
                           "victim": "V2", "skillshot": True}]),
            _shot("s3", 140.0, 146.2, 144.0, out_start=12.4,
                  multi_kill=True, multi_kill_count=2),
            _shot("s4", 160.0, 166.2, 164.0, out_start=18.6,
                  is_finale=True),
            _shot("s5", 180.0, 186.2, 184.0, out_start=24.8),
        ]}
        cfg = one_click._sanitize_cfg({"fps": 30})
        out = one_click.solve_camera_for_shots(plan, cfg)
        presets = []
        for shot in out["shots"]:
            cam = shot["camera"]
            self.assertTrue(cam["solver"].startswith("ai_preset:"))
            preset = cam["solver"].split(":", 1)[1]
            presets.append(preset)
            self.assertIn(preset, camera_presets.CAMERA_PRESETS)
            vp = cam["velocity_profile"]
            self.assertLessEqual(
                vp["max_velocity_deg_per_s"], 2.5 + 0.05)
            for key in cam["scene_keyframes"]:
                self.assertGreaterEqual(key["dist"],
                                        camera_presets.DIST_FLOOR - 0.1)
        # Presets must vary per shot and not repeat back-to-back.
        self.assertGreaterEqual(len(set(presets)), 3)
        for a, b in zip(presets, presets[1:]):
            self.assertNotEqual(a, b)
        # No orbit direction reversal (all non-zero yaw moves same sign).
        signs = []
        for shot in out["shots"]:
            keys = shot["camera"]["scene_keyframes"]
            if not keys:
                continue
            delta = keys[-1]["yaw"] - keys[0]["yaw"]
            if abs(delta) > 1e-3:
                signs.append(1 if delta > 0 else -1)
        self.assertTrue(signs)
        self.assertEqual(len(set(signs)), 1)

    def test_d_ai_preset_is_used_and_direction_reversal_blocked(self):
        plan = {"shots": [
            _shot("s1", 100.0, 106.2, 104.0, out_start=0.0,
                  ai_camera_preset="push_in"),
            _shot("s2", 120.0, 126.2, 124.0, out_start=6.2,
                  ai_camera_preset="orbit_left"),
            _shot("s3", 140.0, 146.2, 144.0, out_start=12.4,
                  ai_camera_preset="orbit_right"),
        ]}
        cfg = one_click._sanitize_cfg({"fps": 30})
        out = one_click.solve_camera_for_shots(plan, cfg)
        self.assertEqual(out["shots"][0]["camera"]["preset"], "push_in")
        self.assertEqual(out["shots"][0]["camera"]["preset_source"], "ai")
        # orbit_left is applied first; a following orbit_right must not
        # reverse the orbit direction.
        self.assertEqual(out["shots"][1]["camera"]["preset"], "orbit_left")
        second = out["shots"][1]["camera"]
        self.assertEqual(second["preset_source"], "ai")
        # Third shot must not flip direction either (and must vary).
        self.assertNotEqual(out["shots"][2]["camera"]["preset"],
                            "orbit_left")
        self.assertNotEqual(out["shots"][2]["camera"]["preset"],
                            "orbit_right")
        signs = []
        for shot in out["shots"]:
            keys = shot["camera"]["scene_keyframes"]
            delta = keys[-1]["yaw"] - keys[0]["yaw"]
            if abs(delta) > 1e-3:
                signs.append(1 if delta > 0 else -1)
        self.assertEqual(len(set(signs)), 1)


class TwoAIWiringTest(_DualRunMixin, unittest.TestCase):
    # --- e. qwen3-vl:4b default + 2-AI applied to both ---------------
    def test_e_default_models_and_one_rerender(self):
        cfg = one_click._sanitize_cfg({})
        self.assertEqual(cfg["vlm_model"], "qwen3-vl:4b")
        self.assertEqual(video_critic.VLM_MODEL, "qwen3-vl:4b")
        self.assertEqual(ai_director.AI_MODEL, "qwen3:4b")
        self.assertTrue(cfg["critic_enabled"])
        self.assertEqual(cfg["critic_max_rounds"], 1)

    def test_e_ai_and_critic_wired_on_both_versions(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, _calls, ai_calls = self._run_dual(td)
            # AI director applied once per version.
            self.assertEqual(len(ai_calls), 2)
            self.assertEqual(set(c["replayonly"] for c in ai_calls),
                             {True, False})
            for vname in ("replayonly", "multiangle"):
                info = result["versions"][vname]
                self.assertIsInstance(info["ai_director"], dict)
                self.assertTrue(info["ai_director"].get("enabled"))
                self.assertEqual(info["critic_model"], "qwen3-vl:4b")
                self.assertTrue(info["critic_complete"])
                self.assertFalse(info["critic_unrated"])
            text = "\n".join(logs)
            # Logs must have [AI] and [CRITIC] model=qwen3-vl:4b for both.
            self.assertIn("[replayonly] [AI]", text)
            self.assertIn("[multiangle] [AI]", text)
            self.assertGreaterEqual(
                text.count("[CRITIC] model=qwen3-vl:4b"), 2)
            self.assertIn("[replayonly] [CRITIC] model=qwen3-vl:4b", text)
            self.assertIn("[multiangle] [CRITIC] model=qwen3-vl:4b", text)

    def test_e_zero_critic_evaluations_not_complete_success(self):
        with tempfile.TemporaryDirectory() as td:
            result, logs, _calls, _ai = self._run_dual(
                td, critic_eval=0)
            self.assertTrue(result["critic_unrated"])
            self.assertFalse(result["critic_complete"])
            for vname in ("replayonly", "multiangle"):
                info = result["versions"][vname]
                self.assertTrue(info["critic_unrated"])
                self.assertFalse(info["critic_complete"])
            text = "\n".join(logs)
            self.assertIn("未評価", text)
            self.assertIn("evaluated=0", text)


if __name__ == "__main__":
    unittest.main()
