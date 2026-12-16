"""fix103: critic think-prefill, multiangle contrast guarantee."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from montage_studio import one_click, video_critic


class CriticPrefillTest(unittest.TestCase):
    def _capture(self):
        calls = []

        def fake_urlopen(req, timeout=None):
            calls.append(json.loads(req.data))

            class R:
                def __enter__(s):
                    return s

                def __exit__(s, *a):
                    pass

                def read(s):
                    return (b'{"message":{"content":'
                            b'"{\\"vividness\\":4,\\"color_harmony\\":3,'
                            b'\\"motion_energy\\":2,\\"adjustments\\":[],'
                            b'\\"reason\\":\\"ok\\"}"}}')
            return R()
        return calls, fake_urlopen

    def test_first_attempt_prefills_empty_think(self):
        calls, fake = self._capture()
        with tempfile.NamedTemporaryFile(
                suffix=".jpg", delete=False) as f:
            f.write(b"x")
            path = f.name
        with mock.patch.object(
                video_critic.urllib.request, "urlopen", fake):
            out = video_critic._ask_vlm(
                "p", [path], "qwen3-vl:4b", "http://x", 5,
                progress=lambda m: None)
        self.assertEqual(out["vividness"], 4)
        self.assertEqual(len(calls), 1)
        msgs = calls[0]["messages"]
        self.assertEqual(msgs[-1]["role"], "assistant")
        self.assertIn("</think>", msgs[-1]["content"])
        # measured: answer-only predict, no thinking budget needed
        self.assertLessEqual(
            calls[0]["options"]["num_predict"], 600)
        self.assertLessEqual(calls[0]["options"]["num_ctx"], 4096)


class MultiangleContrastTest(unittest.TestCase):
    def test_all_filmed_opening_returns_to_recording(self):
        plan = {"sources": {"recording": "rec.mp4",
                            "replay": "match.rofl"},
                "shots": [
                    {"shot_id": "shot-001", "filmed_3d": True,
                     "render_source": "a.webm"},
                    {"shot_id": "shot-002", "filmed_3d": True,
                     "render_source": "b.webm"},
                    {"shot_id": "shot-003", "filmed_3d": True,
                     "render_source": "c.webm"}]}
        out, diag = one_click.assign_render_sources(
            plan, "rec.mp4", {}, progress=lambda m: None)
        self.assertEqual(diag["shot_sources"][0], "recording")
        self.assertGreaterEqual(
            diag["shot_sources"].count("3d"), 1)
        self.assertTrue(diag["contrast_ok"])
        self.assertEqual(out["shots"][0]["render_source"],
                         "rec.mp4")

    def test_no_filmed_contrast_not_ok_honest_diag(self):
        plan = {"sources": {"recording": "rec.mp4",
                            "replay": "match.rofl"},
                "shots": [{"shot_id": "shot-001"},
                          {"shot_id": "shot-002"}]}
        logs = []
        _out, diag = one_click.assign_render_sources(
            plan, "rec.mp4", {}, progress=logs.append)
        self.assertFalse(diag["contrast_ok"])
        self.assertFalse(diag["replay_used"])
        self.assertTrue(any("contrast_ok=False" in m
                            for m in logs))

    def test_replayonly_filmed_clears_skip_render(self):
        plan = {"sources": {"recording": None,
                            "replay": "match.rofl"},
                "shots": [
                    {"shot_id": "shot-001", "filmed_3d": True,
                     "render_source": "a.webm",
                     "skip_render": True,
                     "skip_reason": "fallback_stub"}]}
        out, diag = one_click.assign_render_sources(
            plan, "match.rofl", {"replayonly_mode": True},
            progress=lambda m: None)
        self.assertNotIn("skip_render", out["shots"][0])
        self.assertEqual(diag["shot_sources"], ["3d"])


if __name__ == "__main__":
    unittest.main()
