"""fix55: music-only reuse must not keep a pre-update look.

2026-12-14 PC log (0142 Kalista): after git pull brought
fix53/fix54, production still said
「音楽だけの変更として、前回の映像を再利用します」 and reused
all 4 segments, so the new camera/color/density never appeared.
Aimin: 「これ最初から前回のつかったらあらしくならんくね」.

Bundles are stamped with the app source fingerprint in
_finish(); _music_only_parent only reuses a bundle stamped
with the current fingerprint.  Synthetic data only.
"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from montage_studio.production import (
    _app_fingerprint, _music_only_parent)

PROJECT = {"recording": "/x/rec.mp4", "music": "/x/old.mp3",
           "input_mode": "both"}
NEW = dict(PROJECT, music="/x/new.mp3")


def _bundle(tmp, fingerprint_marker):
    root = Path(tmp) / "20260101-0000_Test_montage.autocine"
    root.mkdir()
    manifest = {
        "project": PROJECT,
        "direction": {"effects_mode": "auto",
                      "requested": {"callout": True}}}
    if fingerprint_marker is not None:
        manifest["app_fingerprint"] = fingerprint_marker
    (root / "manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    return root


class StaleReuseTests(unittest.TestCase):
    def test_fingerprint_is_stable_hex(self):
        first = _app_fingerprint()
        self.assertEqual(first, _app_fingerprint())
        self.assertEqual(len(first), 64)
        int(first, 16)  # hex

    def test_pre_update_bundle_without_stamp_is_not_reused(self):
        with TemporaryDirectory() as tmp:
            _bundle(tmp, None)
            out = Path(tmp) / "20260101-0100_Test_montage.mp4"
            messages = []
            self.assertIsNone(_music_only_parent(
                out, NEW, None, True, True, None,
                progress=messages.append))
            # The user is told why it starts fresh.
            self.assertTrue(any("アプリ更新前" in m
                                for m in messages))

    def test_bundle_from_other_app_version_is_not_reused(self):
        with TemporaryDirectory() as tmp:
            _bundle(tmp, "0" * 64)
            out = Path(tmp) / "20260101-0100_Test_montage.mp4"
            self.assertIsNone(_music_only_parent(
                out, NEW, None, True, True, None))

    def test_current_bundle_is_still_reused_for_music_only(self):
        with TemporaryDirectory() as tmp:
            root = _bundle(tmp, _app_fingerprint())
            out = Path(tmp) / "20260101-0100_Test_montage.mp4"
            messages = []
            self.assertEqual(
                _music_only_parent(out, NEW, None, True, True,
                                   None, progress=messages.append),
                root / "manifest.json")
            self.assertEqual(messages, [])


if __name__ == "__main__":
    unittest.main()
