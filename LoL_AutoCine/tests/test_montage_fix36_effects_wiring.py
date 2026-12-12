"""fix36-E effects + wiring tests (synthetic only, no real machine).

Covers:
* Replay API render validation for DOF / fog / skybox / sun
  direction fields (types checked, None tolerated on read).
* RenderFxSession: modest FX applied only for groups the client
  reports, readback-verified, always restored; absent fields /
  write failure / readback mismatch disable FX and filming would
  proceed as before; failed restore is carried to the next session.
* LUT: a valid .cube replaces the unified grade with lut3d, a
  missing/invalid LUT keeps the exact unified grade, and
  write_grade_lut produces a valid cube.
* setup_gpu_ffmpeg: PATH FFmpeg no longer skips the pinned GPU
  install; a failed install with a system FFmpeg falls back
  instead of stopping the app.
* Wiring: CPU policy / preview / desktop probe-only tools() calls
  pass prefer_nvenc=False; QA records ffmpeg_selection; the
  legacy media.render mix fades out.

No LoL client, GPU, download or real encode is touched.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from core.replay_api import ReplayAPI, ReplayApiError
from montage_studio import media, production_render, render_fx
import setup_gpu_ffmpeg

FX_BEFORE = {
    "cameraMode": "top",
    "depthFogEnabled": False, "depthFogStart": 0, "depthFogEnd": 0,
    "depthFogIntensity": 1,
    "depthFogColor": {"r": 0, "g": 0, "b": 0, "a": 0},
    "heightFogEnabled": False, "heightFogStart": 0,
    "heightFogEnd": 0, "heightFogIntensity": 1,
    "heightFogColor": {"r": 0, "g": 0, "b": 0, "a": 0},
    "depthOfFieldEnabled": False, "depthOfFieldDebug": False,
    "depthOfFieldCircle": 0, "depthOfFieldWidth": 0,
    "depthOfFieldNear": 0, "depthOfFieldMid": 0,
    "depthOfFieldFar": 0,
    "skyboxPath": "", "sunDirection": {"x": 0, "y": 0, "z": 0},
}


class FakeApi:
    """Render dict + write log; optional failure injection."""

    def __init__(self, before=None, fail_writes=0, ignore_writes=False):
        self.state = dict(FX_BEFORE if before is None else before)
        self.writes = []
        self.fail_writes = fail_writes
        self.ignore_writes = ignore_writes

    def render(self):
        return dict(self.state)

    def set_render(self, **kw):
        self.writes.append(dict(kw))
        if self.fail_writes > 0:
            self.fail_writes -= 1
            raise RuntimeError("write failed")
        if not self.ignore_writes:
            self.state.update(kw)


class ReplayApiFxValidationTests(unittest.TestCase):
    def _api(self):
        api = ReplayAPI()
        api.posts = []
        api.post = lambda path, body: api.posts.append((path, body))
        return api

    def test_set_render_accepts_fx_fields(self):
        api = self._api()
        api.set_render(depthFogEnabled=True, depthFogIntensity=0.2,
                       depthFogColor={"r": .1, "g": .2, "b": .3, "a": 1},
                       depthOfFieldCircle=6.0, skyboxPath="sky.dds",
                       sunDirection={"x": 0, "y": -1, "z": 0})
        self.assertEqual(len(api.posts), 1)

    def test_set_render_rejects_wrong_fx_types(self):
        api = self._api()
        for kw in ({"depthFogEnabled": "yes"},
                   {"depthFogIntensity": "0.2"},
                   {"depthFogColor": {"r": 0, "g": 0, "b": 0}},
                   {"sunDirection": {"x": 0, "y": 0}},
                   {"skyboxPath": 3},
                   {"depthOfFieldMid": float("nan")}):
            with self.assertRaises(ReplayApiError, msg=str(kw)):
                api.set_render(**kw)
        self.assertEqual(api.posts, [])

    def test_render_read_tolerates_none_and_validates(self):
        api = self._api()
        api.get = lambda path: dict(FX_BEFORE, depthFogEnabled=None)
        state = api.render()
        self.assertNotIn("depthFogEnabled", state)
        self.assertIn("depthOfFieldEnabled", state)
        api.get = lambda path: dict(FX_BEFORE, heightFogIntensity="x")
        with self.assertRaises(ReplayApiError):
            api.render()


class RenderFxSessionTests(unittest.TestCase):
    def setUp(self):
        render_fx.clear_pending_restore()

    def tearDown(self):
        render_fx.clear_pending_restore()

    def test_apply_and_restore_round_trip(self):
        api = FakeApi()
        with render_fx.filming_render_fx(api) as session:
            self.assertEqual(session.diagnostics["status"], "applied")
            self.assertTrue(session.diagnostics[
                "unverified_on_real_machine"])
            self.assertTrue(api.state["depthFogEnabled"])
            self.assertTrue(api.state["depthOfFieldEnabled"])
            # Skybox / sun are supported but untouched by default.
            self.assertNotIn("skyboxPath", session.applied)
            self.assertNotIn("sunDirection", session.applied)
            # Modest: fog intensity well under the Trial maximum.
            self.assertLess(api.state["depthFogIntensity"], 0.5)
        self.assertTrue(session.diagnostics["restored"])
        for key, value in FX_BEFORE.items():
            self.assertEqual(api.state[key], value, key)

    def test_absent_fields_disable_without_writing(self):
        api = FakeApi(before={"cameraMode": "top"})
        session = render_fx.RenderFxSession(api).apply()
        self.assertEqual(session.diagnostics["status"], "disabled")
        self.assertEqual(api.writes, [])
        self.assertTrue(session.restore())

    def test_partial_groups_only(self):
        before = {"depthFogEnabled": False}
        api = FakeApi(before=before)
        session = render_fx.RenderFxSession(api).apply()
        self.assertEqual(session.diagnostics["status"], "applied")
        self.assertTrue(all(k.startswith("depthFog")
                            for k in session.applied))
        session.restore()
        self.assertFalse(api.state["depthFogEnabled"])

    def test_write_failure_disables_and_restores(self):
        api = FakeApi(fail_writes=1)
        session = render_fx.RenderFxSession(api).apply()
        self.assertEqual(session.diagnostics["status"], "disabled")
        # The restore write still went out after the failed apply.
        self.assertGreaterEqual(len(api.writes), 2)
        self.assertFalse(api.state["depthFogEnabled"])

    def test_readback_mismatch_disables_and_restores(self):
        api = FakeApi(ignore_writes=True)
        session = render_fx.RenderFxSession(api).apply()
        self.assertEqual(session.diagnostics["status"], "disabled")
        self.assertIn("読み戻し", session.diagnostics["reason"])

    def test_failed_restore_carried_to_next_session(self):
        api = FakeApi()
        session = render_fx.RenderFxSession(api).apply()
        api.fail_writes = 1
        self.assertFalse(session.restore())
        self.assertTrue(render_fx.pending_restore())
        # Next session finishes the owed restoration first.
        api2 = FakeApi(before=dict(api.state))
        session2 = render_fx.RenderFxSession(api2).apply()
        self.assertEqual(session2.diagnostics["status"], "applied")
        session2.restore()
        self.assertFalse(api2.state["depthFogEnabled"])
        self.assertEqual(render_fx.pending_restore(), {})

    def test_extra_skybox_only_when_reported(self):
        api = FakeApi()
        session = render_fx.RenderFxSession(
            api, extra={"skyboxPath": "sky.dds",
                        "sunDirection": {"x": 1, "y": 0, "z": 0}}).apply()
        self.assertEqual(session.applied["skyboxPath"], "sky.dds")
        session.restore()
        self.assertEqual(api.state["skyboxPath"], "")
        api = FakeApi(before={"depthFogEnabled": False})
        session = render_fx.RenderFxSession(
            api, extra={"skyboxPath": "sky.dds"}).apply()
        self.assertNotIn("skyboxPath", session.applied)
        session.restore()


class LutTests(unittest.TestCase):
    SHOT = {"output_start": 0, "output_end": 60, "anchor_output": 30}
    STYLE = {"style": "clean", "grade": 0.0, "accent": 0.0}

    def test_no_lut_keeps_unified_grade(self):
        vf = production_render.effect_filter(
            self.STYLE, self.SHOT, lut_path="")
        self.assertIn("curves=all=", vf)
        self.assertIn("colorbalance=", vf)
        self.assertNotIn("lut3d", vf)

    def test_valid_lut_replaces_unified_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            lut = production_render.write_grade_lut(
                Path(tmp) / "grade.cube", size=4)
            self.assertEqual(
                production_render.find_grade_lut(lut), lut)
            vf = production_render.effect_filter(
                self.STYLE, self.SHOT, lut_path=lut)
            self.assertIn("lut3d=file=", vf)
            self.assertNotIn("curves=all=", vf)
            self.assertNotIn("colorbalance=", vf)

    def test_invalid_or_missing_lut_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.cube"
            bad.write_text("LUT_3D_SIZE 4\n0 0 0\n", encoding="ascii")
            self.assertIsNone(production_render.find_grade_lut(bad))
            vf = production_render.effect_filter(
                self.STYLE, self.SHOT, lut_path=str(bad))
            self.assertIn("curves=all=", vf)
            self.assertIsNone(production_render.find_grade_lut(
                str(Path(tmp) / "missing.cube")))

    def test_env_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            lut = production_render.write_grade_lut(
                Path(tmp) / "env.cube", size=2)
            with patch.dict(os.environ,
                            {"MONTAGE_GRADE_LUT": lut}):
                self.assertEqual(
                    production_render.find_grade_lut(), lut)

    def test_write_grade_lut_create_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            lut = production_render.write_grade_lut(
                Path(tmp) / "grade.cube", size=2)
            with self.assertRaises(media.MediaError):
                production_render.write_grade_lut(lut, size=2)


class SetupGpuFfmpegTests(unittest.TestCase):
    def test_needs_install_matrix(self):
        self.assertTrue(setup_gpu_ffmpeg.needs_gpu_install(True, False))
        self.assertTrue(setup_gpu_ffmpeg.needs_gpu_install(False, False))
        self.assertFalse(setup_gpu_ffmpeg.needs_gpu_install(True, True))
        self.assertFalse(setup_gpu_ffmpeg.needs_gpu_install(False, True))

    def test_path_ffmpeg_no_longer_skips_install(self):
        # System FFmpeg present, GPU cache missing, download
        # fails: setup must attempt the install and then fall
        # back (return, not raise) so the app still starts.
        with patch.object(setup_gpu_ffmpeg.sys, "platform", "win32"), \
                patch.object(setup_gpu_ffmpeg, "_system_ffmpeg_ready",
                             return_value=True), \
                patch.object(setup_gpu_ffmpeg, "verified_gpu_binary",
                             return_value=None), \
                patch.object(setup_gpu_ffmpeg.urllib.request, "urlopen",
                             side_effect=OSError("no network")) as dl:
            self.assertIsNone(setup_gpu_ffmpeg.setup())
            dl.assert_called_once()

    def test_gpu_cache_present_skips_download(self):
        with patch.object(setup_gpu_ffmpeg.sys, "platform", "win32"), \
                patch.object(setup_gpu_ffmpeg, "_system_ffmpeg_ready",
                             return_value=True), \
                patch.object(setup_gpu_ffmpeg, "verified_gpu_binary",
                             return_value="C:/gpu/ffmpeg.exe"), \
                patch.object(setup_gpu_ffmpeg.urllib.request, "urlopen",
                             side_effect=AssertionError("must not DL")):
            self.assertIsNone(setup_gpu_ffmpeg.setup())

    def test_no_system_ffmpeg_failure_still_raises(self):
        with patch.object(setup_gpu_ffmpeg.sys, "platform", "win32"), \
                patch.object(setup_gpu_ffmpeg, "_system_ffmpeg_ready",
                             return_value=False), \
                patch.object(setup_gpu_ffmpeg, "verified_gpu_binary",
                             return_value=None), \
                patch.object(setup_gpu_ffmpeg.urllib.request, "urlopen",
                             side_effect=OSError("no network")):
            with self.assertRaises(OSError):
                setup_gpu_ffmpeg.setup()


class WiringTests(unittest.TestCase):
    def _source(self, name):
        return (ROOT / "montage_studio" / name).read_text(
            encoding="utf-8")

    def test_desktop_and_preview_never_probe(self):
        desktop = self._source("desktop.py")
        self.assertNotIn("media.tools()", desktop)
        self.assertGreaterEqual(
            desktop.count("media.tools(prefer_nvenc=False)"), 5)
        self.assertIn("prefer_nvenc=False", self._source("preview.py"))

    def test_cpu_policy_never_probes(self):
        self.assertIn('prefer_nvenc=project.get("encoder_policy","auto")'
                      '!="cpu"', self._source("project.py"))
        self.assertIn("_parent_prefer_nvenc_hint",
                      self._source("production.py"))

    def test_qa_records_ffmpeg_selection(self):
        self.assertIn('qa["ffmpeg_selection"]',
                      self._source("production.py"))
        self.assertIn('qa["ffmpeg_selection"]',
                      self._source("production_render.py"))
        self.assertIn('qa["grade_lut"]',
                      self._source("production_render.py"))

    def test_legacy_render_music_fade(self):
        fragment, fade = media._music_fade_filter(30.0)
        self.assertEqual(fade, 1.2)
        self.assertIn("afade=t=out:st=28.800:d=1.200", fragment)
        self.assertEqual(media._music_fade_filter(0.05), ("", 0.0))
        self.assertEqual(media._music_fade_filter("x"), ("", 0.0))


if __name__ == "__main__":
    unittest.main()
