# -*- coding: utf-8 -*-
"""Kill-scene mapping / duplicate / range / critic / shot-diversity tests.

All tests use synthetic data or the bundled LUT/cube files (read-only).
No ffmpeg, Ollama, or real recordings are touched.
"""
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

from montage_studio import ai_director
from montage_studio import killscene
from montage_studio import one_click
from montage_studio import video_critic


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
    (base / "highlight.mp4").write_bytes(b"highlight")
    (base / "ClipEvents.json").write_text(json.dumps({
        clip_name: _clip_event(
            "DOR", recOffsetSec=rec_offset, clipEndTime=120.0),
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
            {"EventName": "ChampionKill", "EventTime": 105.0,
             "KillerName": "Me", "VictimName": "V1"},
            {"EventName": "ChampionKill", "EventTime": 150.0,
             "KillerName": "Me", "VictimName": "V2"},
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


def _shot(sid="shot-001", start=101.0, end=106.2, anchor=105.0,
          **kw):
    base = {
        "shot_id": sid,
        "start": start,
        "end": end,
        "anchor_time": anchor,
        "kill_time": anchor,
        "output_start": 0.0,
        "output_end": end - start,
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


class TimeMappingTest(unittest.TestCase):
    def test_kill_time_with_and_without_offset(self):
        self.assertEqual(
            killscene.map_time_to_source_position(112.551), 112.551)
        self.assertEqual(
            killscene.map_time_to_source_position(112.551, 107.0),
            5.551)
        with self.assertRaises(killscene.KillMappingError):
            killscene.map_time_to_source_position(3.0, 10.0)

    def test_window_maps_with_clip_offset(self):
        res = killscene.map_window_to_source(
            101.0, 106.2, 105.0, 100.0, 20.0)
        self.assertEqual(res["source_start"], 1.0)
        self.assertEqual(res["source_end"], 6.2)
        self.assertEqual(res["source_anchor"], 5.0)

    def test_window_without_offset_is_identity(self):
        res = killscene.map_window_to_source(
            108.551, 113.751, 112.551, 0.0, 1161.433)
        self.assertEqual(res["source_start"], 108.551)
        self.assertEqual(res["source_anchor"], 112.551)

    def test_out_of_range_window_raises_not_clamped(self):
        with self.assertRaises(killscene.KillMappingError):
            killscene.map_window_to_source(
                496.0, 501.2, 500.0, 0.0, 53.35)
        with self.assertRaises(killscene.KillMappingError):
            killscene.map_window_to_source(
                98.0, 103.2, 102.0, 100.0, 20.0,
                allow_start_pad=False)
        # start-pad is only allowed for the full recording
        padded = killscene.map_window_to_source(
            -2.0, 3.2, 2.0, 0.0, 60.0, allow_start_pad=True,
            start_pad_limit=5.0)
        self.assertLess(padded["source_start"], 0.0)
        with self.assertRaises(killscene.KillMappingError):
            killscene.map_window_to_source(
                -2.0, 3.2, 2.0, 0.0, 60.0, allow_start_pad=False,
                start_pad_limit=5.0)


class DuplicateDetectionTest(unittest.TestCase):
    def test_same_interval_same_source_detected(self):
        shots = [
            _shot("a", start=100.0, end=105.2, render_source="f.mp4",
                  source_offset=0.0),
            _shot("b", start=100.0, end=105.2, render_source="f.mp4",
                  source_offset=0.0),
        ]
        issues = killscene.detect_duplicate_intervals(shots)
        self.assertEqual(len(issues), 1)
        self.assertEqual({issues[0]["a"], issues[0]["b"]}, {"a", "b"})

    def test_offset_equivalent_intervals_detected(self):
        shots = [
            _shot("a", start=101.0, end=106.2, render_source="c.mp4",
                  source_offset=100.0),
            _shot("b", start=101.0, end=106.2, render_source="c.mp4",
                  source_offset=100.0),
        ]
        self.assertEqual(
            len(killscene.detect_duplicate_intervals(shots)), 1)

    def test_same_kill_from_clip_and_full_detected_across_sources(self):
        shots = [
            _shot("full", start=100.0, end=105.2,
                  render_source="full.mp4", source_offset=0.0),
            _shot("clip", start=100.0, end=105.2,
                  render_source="clip.mp4", source_offset=95.0),
        ]
        self.assertEqual(killscene.detect_duplicate_intervals(shots), [])
        issues = killscene.detect_duplicate_intervals(
            shots, across_sources=True)
        self.assertEqual(len(issues), 1)
        self.assertEqual({issues[0]["a"], issues[0]["b"]},
                         {"full", "clip"})

    def test_distinct_intervals_or_sources_not_flagged(self):
        shots = [
            _shot("a", start=100.0, end=105.2, render_source="f.mp4"),
            _shot("b", start=140.0, end=145.2, render_source="f.mp4"),
            _shot("c", start=100.0, end=105.2, render_source="g.mp4"),
        ]
        self.assertEqual(killscene.detect_duplicate_intervals(shots), [])


class DorContextTest(unittest.TestCase):
    def test_dor_metadata_offsets_and_events(self):
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            ctx = killscene.load_dor_context(
                str(folder / "DOR test clip.mp4"))
            self.assertEqual(ctx["kind"], "dor")
            clip = ctx["clips"]["dor test clip.mp4"]
            self.assertEqual(clip["start_offset"], 100.0)
            self.assertEqual(clip["offset_basis"],
                             "ClipEvents.recOffsetSec")
            self.assertEqual(ctx["full"]["name"], "full.mp4")
            self.assertEqual([e["time"] for e in ctx["events"]],
                             [105.0, 150.0])
            # highlight.mp4 is not in the mapping table: full recording is
            # automatically offered as the first candidate.
            cands = killscene.candidate_sources(
                ctx, str(folder / "highlight.mp4"), anchor_time=105.0)
            self.assertEqual(cands[0]["path"], str(folder / "full.mp4"))
            self.assertEqual(cands[0]["offset"], 0.0)

    def test_selected_clip_uses_its_rec_offset(self):
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            ctx = killscene.load_dor_context(
                str(folder / "DOR test clip.mp4"))
            cands = killscene.candidate_sources(
                ctx, str(folder / "DOR test clip.mp4"), anchor_time=105.0)
        self.assertEqual(cands[0]["kind"], "dor_clip")
        self.assertEqual(cands[0]["offset"], 100.0)


class ApplyKillMappingTest(unittest.TestCase):
    def _probe(self, clip_dur=20.0, full_dur=200.0, plain_dur=53.35):
        def fake(path):
            name = Path(str(path)).name.lower()
            if "clip" in name:
                dur = clip_dur
            elif name.startswith("full"):
                dur = full_dur
            else:
                dur = plain_dur
            return {"duration": dur, "width": 1920, "height": 1080,
                    "fps": 60.0, "audio": None}
        return fake

    def test_highlight_in_dor_folder_uses_full_recording(self):
        cfg = one_click._sanitize_cfg({})
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            plan = {"shots": [_shot("shot-001", 101.0, 106.2, 105.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=self._probe()):
                out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "highlight.mp4"), cfg,
                    events=[], progress=lambda _m: None)
        shot = out["shots"][0]
        self.assertEqual(diag["mode"], "dor_folder")
        self.assertTrue(diag["warnings"])
        self.assertTrue(shot["render_source"].endswith("full.mp4"))
        self.assertEqual(shot["source_offset"], 0.0)
        self.assertEqual(shot["source_mapping"]["source_anchor"], 105.0)

    def test_clip_selected_maps_with_offset(self):
        cfg = one_click._sanitize_cfg({})
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            plan = {"shots": [_shot("shot-001", 101.0, 106.2, 105.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=self._probe()):
                out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "DOR test clip.mp4"), cfg,
                    events=[], progress=lambda _m: None)
        shot = out["shots"][0]
        self.assertTrue(shot["render_source"].endswith(
            "DOR test clip.mp4"))
        self.assertEqual(shot["source_offset"], 100.0)
        self.assertEqual(shot["source_mapping"]["source_anchor"], 5.0)
        self.assertEqual(shot["source_mapping"]["source_start"], 1.0)
        self.assertEqual(shot["source_mapping"]["source_end"], 6.2)
        # _prepare_shot_timing uses the same offset
        ss, dur, kill_rel, pad, total = one_click._prepare_shot_timing(
            shot, 20.0, cfg)
        self.assertAlmostEqual(ss, 1.0, places=3)
        self.assertAlmostEqual(kill_rel, 4.0, places=2)
        self.assertAlmostEqual(total, 5.2, places=2)

    def test_plain_recording_no_offset(self):
        cfg = one_click._sanitize_cfg({})
        with tempfile.TemporaryDirectory() as td:
            rec = Path(td) / "rec.mp4"
            rec.write_bytes(b"x")
            plan = {"shots": [_shot("shot-001", 26.0, 31.2, 30.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=self._probe(plain_dur=60.0)):
                out, diag = one_click.apply_kill_mapping(
                    plan, str(rec), cfg, events=[],
                    progress=lambda _m: None)
        self.assertEqual(diag["mode"], "recording(offset=0)")
        shot = out["shots"][0]
        self.assertEqual(shot["render_source"], str(rec))
        self.assertEqual(shot["source_offset"], 0.0)
        self.assertEqual(shot["source_mapping"]["source_anchor"], 30.0)

    def test_out_of_range_kill_raises_instead_of_tail_fallback(self):
        cfg = one_click._sanitize_cfg({})
        with tempfile.TemporaryDirectory() as td:
            rec = Path(td) / "rec.mp4"
            rec.write_bytes(b"x")
            plan = {"shots": [_shot("shot-001", 496.0, 501.2, 500.0)]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=self._probe(plain_dur=53.35)):
                with self.assertRaises(killscene.KillMappingError) as cm:
                    one_click.apply_kill_mapping(
                        plan, str(rec), cfg, events=[],
                        progress=lambda _m: None)
        self.assertIn("対応付け", str(cm.exception))
        self.assertIn("53.350", str(cm.exception))
        # _prepare_shot_timing must also raise, never clamp to the tail.
        with self.assertRaises(ValueError):
            one_click._prepare_shot_timing(
                _shot("x", 496.0, 501.2, 500.0), 53.35, cfg)

    def test_duplicate_interval_is_replaced_with_another_kill(self):
        cfg = one_click._sanitize_cfg({})
        events = [
            {"time": 105.0, "type": "kill", "victim": "V1",
             "skillshot": False, "multi_kill_count": 1},
            {"time": 150.0, "type": "kill", "victim": "V2",
             "skillshot": False, "multi_kill_count": 1},
        ]
        with tempfile.TemporaryDirectory() as td:
            folder = _make_dor_folder(td)
            plan = {"shots": [
                _shot("shot-001", 101.0, 106.2, 105.0),
                _shot("shot-002", 101.0, 106.2, 105.0),
            ]}
            with mock.patch.object(one_click, "_probe_video_info",
                                   side_effect=self._probe()):
                out, diag = one_click.apply_kill_mapping(
                    plan, str(folder / "full.mp4"), cfg,
                    events=events, progress=lambda _m: None)
        shots = out["shots"]
        self.assertEqual([s["anchor_time"] for s in shots],
                         [105.0, 150.0])
        self.assertEqual(diag["replacements"][0]["from"], 105.0)
        self.assertEqual(diag["replacements"][0]["to"], 150.0)
        self.assertEqual(shots[1]["source_mapping"]["kill_time"], 150.0)
        self.assertEqual(
            killscene.detect_duplicate_intervals(shots), [])


class ShotDiversityTest(unittest.TestCase):
    def test_selected_kills_spread_across_match_timeline(self):
        cfg = one_click._sanitize_cfg({})
        seg = {"start": 0.0, "end": 26.0, "duration": 26.0,
               "bpm": 120.0,
               "beats_in": [0.5 * i for i in range(60)],
               "downbeats_in": [0.0, 2.0, 4.0], "climax_t": 21.0,
               "energy_curve": [0.5] * 52}
        # 30 kills across 112..1108s; late kills carry skillshot/multi
        # bonuses so the old pure score sort chose only the last 5.
        times = [112.0 + i * (996.0 / 29.0) for i in range(30)]
        events = []
        for i, t in enumerate(times):
            events.append({
                "time": round(t, 3), "type": "kill",
                "killer": "Me", "victim": f"V{i}", "assists": [],
                "position": None,
                "multi_kill_count": 3 if i >= 25 else 1,
                "skillshot": i >= 23,
            })
        plan = one_click.plan_shots(events, seg, cfg)
        kills = sorted(s["anchor_time"] for s in plan["shots"])
        self.assertEqual(len(kills), 5)
        self.assertLessEqual(kills[0], 300.0)
        self.assertGreaterEqual(kills[-1], 900.0)
        self.assertGreater(kills[-1] - kills[0], 700.0)
        # no two selected shots collapse onto the same source tail
        self.assertGreater(min(b - a for a, b in zip(kills, kills[1:])),
                           5.0)
        for shot in plan["shots"]:
            self.assertLessEqual(
                shot["start"], shot["kill_time"] - 4.0)


class CriticDefaultsTest(unittest.TestCase):
    def test_default_model_and_start_bat_use_qwen3_vl(self):
        cfg = one_click._sanitize_cfg({})
        self.assertEqual(cfg["vlm_model"], "qwen3-vl:4b")
        self.assertEqual(video_critic.VLM_MODEL, "qwen3-vl:4b")
        bat = (ROOT / "START.bat").read_text(encoding="utf-8")
        self.assertIn("MONTAGE_VLM_MODEL=qwen3-vl:4b", bat)
        self.assertNotIn("ornith-1.5:9b", bat)

    def test_quiet_shots_are_still_evaluated(self):
        plan = {"shots": [_shot("shot-001", ai_tier="quiet")]}
        ev = video_critic._normalise_evaluation({
            "vividness": 5, "color_harmony": 5, "motion_energy": 5,
            "adjustments": []})
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(video_critic, "extract_shot_frames",
                                  return_value=[("kill", "f.png")]), \
                mock.patch.object(video_critic, "evaluate_shot",
                                  return_value=ev) as m_eval:
            out, changed = video_critic.critic_round(
                plan, "video.mp4", one_click._sanitize_cfg({}), tmp,
                progress=lambda _m: None)
        m_eval.assert_called_once()
        diag = out["critic"]
        self.assertEqual(diag["evaluated"], 1)
        self.assertEqual(diag["quiet_shots"], 0)
        self.assertEqual(diag["quiet_in_plan"], 1)
        self.assertFalse(diag.get("error"))
        self.assertEqual(changed, 0)

    def test_no_evaluations_is_reported_with_reason(self):
        plan = {"shots": [_shot("shot-001")]}
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(video_critic, "extract_shot_frames",
                                  return_value=[]):
            out, changed = video_critic.critic_round(
                plan, "video.mp4", one_click._sanitize_cfg({}), tmp,
                progress=lambda _m: None)
        diag = out["critic"]
        self.assertEqual(diag["error"], "no_evaluations")
        self.assertIn("shot-001: no_frames", diag["reason"])
        self.assertEqual(changed, 0)

    def test_vlm_timeout_and_single_frame_cap(self):
        self.assertGreaterEqual(video_critic.VLM_TIMEOUT, 300)
        frame_cap = int(getattr(video_critic, "VLM_MAX_FRAMES", 3))
        self.assertGreaterEqual(frame_cap, 1)


class AiDirectorPromptTest(unittest.TestCase):
    def test_prompt_mentions_gap_energy_and_allows_medium_opening(self):
        plan = {
            "music": {"bpm": 120.0, "duration": 26.0, "climax_t": 21.0,
                      "energy_curve": [0.2, 0.9, 0.4, 1.0]},
            "shots": [
                _shot("shot-001", anchor=10.0, output_start=0.0,
                      output_end=5.0),
                _shot("shot-002", anchor=20.0, output_start=5.0,
                      output_end=10.0, skillshot=True),
            ],
        }
        prompt = ai_director._build_prompt(plan)
        self.assertIn("gap_from_prev_kill=", prompt)
        self.assertIn("music_energy=", prompt)
        self.assertNotIn("opening=quiet", prompt)
        self.assertIn("全ショットを quiet にしない", prompt)

    def test_all_quiet_ai_tiers_are_floored_to_medium(self):
        plan = {"shots": [_shot("s1"), _shot("s2")]}
        ai = {"shots": [
            {"shot_id": "s1", "tier": "quiet", "reason": "a"},
            {"shot_id": "s2", "tier": "quiet", "reason": "b"},
        ]}
        out = ai_director._validate_and_apply(plan, ai)
        self.assertEqual(out["shots"][0]["ai_tier"], "medium")
        self.assertEqual(out["ai_director"]["quiet_all_fixed"], 1)

    def test_cache_key_versioned(self):
        plan = {"shots": [_shot("s1")]}
        key = ai_director._cache_key(plan)
        self.assertEqual(len(key), 16)
        with mock.patch.object(ai_director, "CACHE_VERSION", 999):
            self.assertNotEqual(ai_director._cache_key(plan), key)


class LutAuditTest(unittest.TestCase):
    def test_bundled_purple_luts_are_rejected_by_audit(self):
        cfg = one_click._sanitize_cfg({
            "lut_dir": str(ROOT / "luts")})
        logs = []
        audit = one_click.audit_luts(cfg, progress=logs.append)
        self.assertIn("warm", audit)
        for name in ("warm", "greencut", "sun"):
            info = audit.get(name)
            if not info:
                continue
            if info["path"] and Path(info["path"]).is_file():
                self.assertFalse(
                    info["valid"],
                    f"{name} LUT should be flagged as lifted/cast: "
                    f"{info}")
                self.assertTrue(info["reason"])

    def test_select_lut_skips_invalid_cube(self):
        cfg = one_click._sanitize_cfg({
            "lut_dir": str(ROOT / "luts")})
        for shot in ({"ai_lut": "warm"}, {"ai_lut": "greencut"},
                     {"ai_lut": "sun"}):
            self.assertIsNone(one_click._select_lut(shot, cfg))

    def test_neutral_cube_is_accepted(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "neutral.cube"
            lines = ["TITLE \"neutral\"", "LUT_3D_SIZE 2"]
            for b in (0.0, 1.0):
                for g in (0.0, 1.0):
                    for r in (0.0, 1.0):
                        lines.append(f"{r} {g} {b}")
            p.write_text("\n".join(lines), encoding="utf-8")
            info = one_click._inspect_lut_cube(str(p))
        self.assertTrue(info["valid"], info)


if __name__ == "__main__":
    unittest.main()
