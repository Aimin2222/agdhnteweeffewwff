"""fix236: GPU default route + render cache fingerprint
+ filming session/probe dedupe.

Cache 0/11 root cause: prerender cfg lacked the AI base
grade render_final_mp4 applies (cfg_changed on every
shot), and non-pixel cfg/shot fields mutated between
prerender and render / during round 1 invalidated all.
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import one_click as oc
from montage_studio import replay_film as rf


class GpuRoute(unittest.TestCase):
    def test_gpu_is_default(self):
        r = oc._gpu_route(True)
        self.assertEqual(r, {"path": "gpu",
                             "reason": "gpu_default",
                             "degraded": False})

    def test_probe_failure_cpu_safe_degraded(self):
        r = oc._gpu_route(False)
        self.assertEqual(r["path"], "cpu-safe")
        self.assertEqual(r["reason"], "nvenc_probe_failed")
        self.assertTrue(r["degraded"])

    def test_circuit_and_force_cpu_safe_degraded(self):
        self.assertTrue(
            oc._gpu_route(True, circuit_tripped=True)
            ["degraded"])
        self.assertEqual(
            oc._gpu_route(True, force_cpu=True)["path"],
            "cpu-safe")

    def test_bench_cpu_is_named_not_degraded(self):
        r = oc._gpu_route(True, bench_encode="cpu",
                          lut="cpu")
        self.assertEqual(r["path"], "gpu")
        self.assertEqual(
            r["reason"],
            "bench_measured_cpu_faster:encode,lut")
        self.assertFalse(r["degraded"])


class CacheFingerprint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.src = Path(self._tmp.name) / "clip.webm"
        self.src.write_bytes(b"x" * 100)
        self.shot = {"shot_id": "shot-001",
                     "render_source": str(self.src),
                     "ai_camera_preset": "orbit_left",
                     "game_audio": {"pid": 1, "rms": 10}}
        self.cfg = {"fps": 60, "resolution": (1920, 1080),
                    "bgm_volume": 0.55, "game_volume": 0.9}

    def tearDown(self):
        self._tmp.cleanup()

    def test_nonpixel_cfg_mutation_still_hits(self):
        # round-1 grade/mix mutations + critic/VLM cfg
        fp = oc._shot_render_fingerprint(
            self.shot, self.cfg)
        cfg2 = dict(self.cfg, bgm_volume=0.3,
                    game_volume=0.5, ai_beat_pulse=0.4,
                    ai_sfx_ducking="none",
                    fade_in_seconds=0.0,
                    critic_max_rounds=1,
                    vlm_model="other", parallel_workers=8,
                    target_player="someone")
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, self.shot, cfg2), (True, "match"))

    def test_pixel_cfg_change_still_named(self):
        fp = oc._shot_render_fingerprint(
            self.shot, self.cfg)
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, self.shot,
                dict(self.cfg, bloom_opacity=0.3)),
            (False, "cfg_changed"))
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, self.shot,
                dict(self.cfg, ai_base_lut="warm")),
            (False, "cfg_changed"))

    def test_lut_map_change_invalidates(self):
        a = dict(self.cfg, luts={"warm": "warm.cube"})
        b = dict(self.cfg, luts={"warm": "other.cube"})
        self.assertNotEqual(oc._cfg_fingerprint(a),
                            oc._cfg_fingerprint(b))

    def test_game_audio_diag_does_not_invalidate(self):
        fp = oc._shot_render_fingerprint(
            self.shot, self.cfg)
        shot2 = dict(self.shot, game_audio={
            "pid": 999, "rms": 42, "anchors_n": 100})
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, shot2, self.cfg), (True, "match"))

    def test_repaired_source_named_source_changed(self):
        fp = oc._shot_render_fingerprint(
            self.shot, self.cfg)
        other = Path(self._tmp.name) / "fixed.mp4"
        other.write_bytes(b"y" * 100)
        shot2 = dict(self.shot, render_source=str(other))
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, shot2, self.cfg),
            (False, "source_changed"))

    def test_base_grade_shared_prerender_and_render(self):
        plan = {"ai_master": {"base_grade": {
            "lut": "warm", "saturation": 1.1,
            "contrast": 1.05}}}
        pcfg, applied = oc._apply_base_grade_cfg(
            dict(self.cfg), plan)
        self.assertTrue(applied)
        fp = oc._shot_render_fingerprint(self.shot, pcfg)
        rcfg, _ = oc._apply_base_grade_cfg(
            dict(self.cfg), plan)
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, self.shot, rcfg), (True, "match"))
        # without the wiring (old prerender) it missed
        self.assertEqual(
            oc._prerender_reuse_decision(
                fp, self.shot, self.cfg),
            (False, "cfg_changed"))

    def test_no_base_grade_no_change(self):
        cfg, applied = oc._apply_base_grade_cfg(
            self.cfg, {"ai_master": {}})
        self.assertFalse(applied)
        self.assertIs(cfg, self.cfg)


class FilmSession(unittest.TestCase):
    def _fake_http(self, state):
        calls = []

        def fake(method, path, payload=None, timeout=3.0):
            calls.append((method, dict(payload or {})))
            if method == "GET":
                return dict(state)
            state.update(payload or {})
            return {}
        return calls, fake

    def test_hud_applied_once_per_session(self):
        state = {k: True for k in rf.HUD_FLAGS}
        state.update(nearClip=10.0, farClip=8000.0)
        calls, fake = self._fake_http(state)
        with mock.patch.object(rf, "_http", fake):
            with rf.film_session(lambda m: None):
                for _ in range(3):
                    saved = rf._hide_hud(lambda m: None)
                    clip = rf._apply_near_clip(
                        lambda m: None)
                    rf._restore_near_clip(
                        clip, lambda m: None)
                    rf._restore_hud(saved, lambda m: None)
                    # still hidden between shots
                    self.assertFalse(state["interfaceAll"])
                    self.assertEqual(state["nearClip"], 300.0)
            # restored at session end
            self.assertTrue(state["interfaceAll"])
            self.assertEqual(state["nearClip"], 10.0)
        posts = [c for c in calls if c[0] == "POST"]
        # hide + nearclip + restore nearclip + restore hud
        self.assertEqual(len(posts), 4)

    def test_no_session_restores_per_shot(self):
        state = {k: True for k in rf.HUD_FLAGS}
        calls, fake = self._fake_http(state)
        with mock.patch.object(rf, "_http", fake):
            saved = rf._hide_hud(lambda m: None)
            rf._restore_hud(saved, lambda m: None)
        self.assertTrue(state["interfaceAll"])
        self.assertEqual(
            len([c for c in calls if c[0] == "POST"]), 2)

    def test_session_reapplies_after_reset(self):
        state = {k: True for k in rf.HUD_FLAGS}
        calls, fake = self._fake_http(state)
        with mock.patch.object(rf, "_http", fake):
            with rf.film_session(lambda m: None):
                rf._hide_hud(lambda m: None)
                state["interfaceAll"] = True  # client reset
                rf._hide_hud(lambda m: None)
                self.assertFalse(state["interfaceAll"])


class ProbeCombined(unittest.TestCase):
    def test_one_ffprobe(self):
        payload = (
            '{"streams":[{"width":1920,"height":1080,'
            '"r_frame_rate":"60/1","codec_name":"vp9"}],'
            '"packets":[{"pts_time":"0.0"},'
            '{"pts_time":"0.5"},{"pts_time":"1.0"}]}')
        proc = mock.Mock(stdout=payload)
        with mock.patch(
                "subprocess.run", return_value=proc) as run:
            probe, frames = rf._probe_filmed_file("x.webm")
        self.assertEqual(run.call_count, 1)
        self.assertIn("1920", probe)
        self.assertEqual(frames, (3, 1.0, 2.0))


if __name__ == "__main__":
    unittest.main()
