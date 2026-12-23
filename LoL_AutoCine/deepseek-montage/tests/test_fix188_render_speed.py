import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

# VM layout: load the staged one_click.py directly, stubbing
# the package-only killscene import.  On the PC the same
# assertions hold for montage_studio.one_click.
try:
    from montage_studio import one_click as oc
except Exception:  # VM staging layout
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    _root = Path(__file__).resolve().parents[1]
    _SRC = _root / "stage188" / "one_click.py"
    if not _SRC.exists():
        _SRC = _root / "one_click.py"
    _spec = importlib.util.spec_from_file_location(
        "one_click_fix188", _SRC)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)


class T(unittest.TestCase):
    def zoom(self, cfg=None):
        return oc._zoom_filter("1.07", "3", "-2", 1920, 1080,
                               60, cfg)

    def test_default_fast_keeps_2x_geometry(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            f = self.zoom()
        # 2x input geometry (subpixel x/y), zoompan outputs
        # 1080p directly, no lanczos downscale pass.
        self.assertIn("scale=3840:2160:flags=bicubic", f)
        self.assertIn("s=1920x1080", f)
        self.assertIn("2*(3)", f)
        self.assertNotIn("lanczos", f)

    def test_legacy_zoompan_coexists(self):
        with mock.patch.dict(
                os.environ, {"MONTAGE_ZOOM_MODE": "zoompan"}):
            f = self.zoom()
        self.assertEqual(
            f,
            "scale=3840:2160:flags=lanczos,"
            "zoompan=z='1.07':d=1:"
            "x='iw/2-(iw/zoom/2)+2*(3)':"
            "y='ih/2-(ih/zoom/2)+2*(-2)':"
            "s=3840x2160:fps=60,"
            "scale=1920:1080:flags=lanczos")

    def test_bicubic2x_and_crop_coexist(self):
        with mock.patch.dict(
                os.environ, {"MONTAGE_ZOOM_MODE": "bicubic2x"}):
            f = self.zoom()
        self.assertIn("s=3840x2160", f)
        self.assertIn("scale=1920:1080:flags=bicubic", f)
        with mock.patch.dict(
                os.environ, {"MONTAGE_ZOOM_MODE": "crop"}):
            self.assertTrue(self.zoom().startswith("crop="))
        # cfg path + unknown value falls back to fast
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("s=1920x1080",
                          self.zoom({"zoom_mode": "bogus"}))

    def test_minterp_default_unchanged_bilat_optin(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                oc._minterp_filter(60),
                ",minterpolate=fps=60:mi_mode=mci"
                ":mc_mode=aobmc:me_mode=bidir:vsbmc=1")
        with mock.patch.dict(
                os.environ, {"MONTAGE_MINTERP_ME": "bilat"}):
            self.assertIn("me_mode=bilat",
                          oc._minterp_filter(60))
        with mock.patch.dict(
                os.environ, {"MONTAGE_MINTERP_ME": "x;evil"}):
            self.assertIn("me_mode=bidir",
                          oc._minterp_filter(60))

    def test_hash_separates_zoom_modes(self):
        shot = {"shot_id": "shot-001"}
        with mock.patch.dict(os.environ, {}, clear=True):
            h_fast = oc._shot_render_hash(shot, {})
        with mock.patch.dict(
                os.environ, {"MONTAGE_ZOOM_MODE": "zoompan"}):
            h_legacy = oc._shot_render_hash(shot, {})
        self.assertNotEqual(h_fast, h_legacy)


if __name__ == "__main__":
    unittest.main()
