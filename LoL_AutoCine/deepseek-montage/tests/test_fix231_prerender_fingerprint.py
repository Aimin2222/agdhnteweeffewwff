"""fix231: prerender fingerprint = whole shot + full cfg
+ source material identity; mismatch reason named.
Alternatives paperwork: none exists in main (checked);
chosen reason/final values stay required as before."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc


class Fingerprint(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.src = Path(self._tmp.name) / "clip.mp4"
        self.src.write_bytes(b"x" * 100)
        self.shot = {"shot_id": "shot-001",
                     "render_source": str(self.src),
                     "ai_camera_preset": "orbit_left"}
        self.cfg = {"fps": 60, "resolution": "1920x1080"}
        self.fp = oc._shot_render_fingerprint(
            self.shot, self.cfg)

    def tearDown(self):
        self._tmp.cleanup()

    def test_match_reuses(self):
        self.assertEqual(
            oc._prerender_reuse_decision(
                self.fp, self.shot, self.cfg),
            (True, "match"))

    def test_shot_change_named(self):
        shot = dict(self.shot, ai_camera_preset="push_in")
        self.assertEqual(
            oc._prerender_reuse_decision(
                self.fp, shot, self.cfg),
            (False, "shot_changed"))

    def test_cfg_change_named(self):
        self.assertEqual(
            oc._prerender_reuse_decision(
                self.fp, self.shot, dict(self.cfg, fps=30)),
            (False, "cfg_changed"))

    def test_source_replaced_same_path_named(self):
        self.src.write_bytes(b"y" * 200)
        self.assertEqual(
            oc._prerender_reuse_decision(
                self.fp, self.shot, self.cfg),
            (False, "source_changed"))

    def test_no_fingerprint_named(self):
        self.assertEqual(
            oc._prerender_reuse_decision(
                None, self.shot, self.cfg),
            (False, "no_fingerprint"))

    def test_reason_metadata_does_not_change_hash(self):
        a = dict(self.shot, reason="a")
        b = dict(self.shot, reason="b")
        self.assertEqual(oc._shot_render_hash(a, self.cfg),
                         oc._shot_render_hash(b, self.cfg))


class Alternatives(unittest.TestCase):
    def test_no_alternatives_paperwork_required(self):
        src = Path(ad.__file__).read_text(
            encoding="utf-8", errors="replace")
        self.assertNotIn('"alternatives"', src)
        # chosen reason stays in the output schema
        self.assertIn("演出理由を日本語1文40字以内", src)


if __name__ == "__main__":
    unittest.main()
