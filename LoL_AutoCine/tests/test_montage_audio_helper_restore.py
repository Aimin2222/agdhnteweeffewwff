"""Audio-helper base64 bundle restore (synthetic bytes only).

The real lol_audio_helper.exe is not used as a fixture; these tests
build tiny bundles in the shipped format ("# size:" / "# sha256:"
header lines plus wrapped base64) and verify restore, verification
failures, and the never-overwrite rule.
"""
import base64
import hashlib
import tempfile
import unittest
from pathlib import Path

from montage_studio.live_capture import _restore_audio_helper
from montage_studio.planner import PlanError

DATA = bytes(range(256)) * 3 + b"\x00\xffsynthetic-helper"


def bundle_text(data=DATA, size=None, sha=None, header=True):
    lines = []
    if header:
        lines.append("# lol_audio_helper.exe (base64 bundle for automatic restore)")
        lines.append(f"# size: {len(data) if size is None else size}")
        lines.append(
            f"# sha256: {hashlib.sha256(data).hexdigest() if sha is None else sha}")
    encoded = base64.b64encode(data).decode("ascii")
    lines.extend(encoded[i:i + 76] for i in range(0, len(encoded), 76))
    return "\n".join(lines) + "\n"


class AudioHelperRestoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin_dir = Path(self.tmp.name) / "tools" / "bin"
        self.bin_dir.mkdir(parents=True)
        self.helper = self.bin_dir / "lol_audio_helper.exe"
        self.bundle = self.bin_dir / "lol_audio_helper.exe.b64"

    def write_bundle(self, text):
        self.bundle.write_text(text, encoding="ascii")

    def test_restores_missing_helper_and_verifies(self):
        self.write_bundle(bundle_text())
        self.assertTrue(_restore_audio_helper(self.helper))
        self.assertEqual(self.helper.read_bytes(), DATA)
        # No tmp file is left behind.
        self.assertEqual(
            sorted(p.name for p in self.bin_dir.iterdir()),
            ["lol_audio_helper.exe", "lol_audio_helper.exe.b64"])

    def test_existing_helper_is_never_overwritten(self):
        self.helper.write_bytes(b"already here")
        # Even a corrupt bundle must not be consulted or applied.
        self.write_bundle("not base64 at all!!!")
        self.assertTrue(_restore_audio_helper(self.helper))
        self.assertEqual(self.helper.read_bytes(), b"already here")

    def test_no_bundle_returns_false_and_creates_nothing(self):
        self.assertFalse(_restore_audio_helper(self.helper))
        self.assertFalse(self.helper.exists())
        self.assertEqual(list(self.bin_dir.iterdir()), [])

    def test_corrupt_base64_stops_with_japanese_error(self):
        text = bundle_text()
        head, _, _ = text.partition("\n")
        self.write_bundle(
            head + "\n# size: 3\n# sha256: " + "0" * 64 + "\n!!!not-b64!!!\n")
        with self.assertRaises(PlanError) as ctx:
            _restore_audio_helper(self.helper)
        self.assertIn("音声ヘルパー", str(ctx.exception))
        self.assertFalse(self.helper.exists())
        self.assertEqual(
            [p.name for p in self.bin_dir.iterdir()],
            ["lol_audio_helper.exe.b64"])

    def test_size_mismatch_stops(self):
        self.write_bundle(bundle_text(size=len(DATA) + 1))
        with self.assertRaises(PlanError) as ctx:
            _restore_audio_helper(self.helper)
        self.assertIn("サイズ不一致", str(ctx.exception))
        self.assertFalse(self.helper.exists())

    def test_sha256_mismatch_stops(self):
        self.write_bundle(bundle_text(sha="0" * 64))
        with self.assertRaises(PlanError) as ctx:
            _restore_audio_helper(self.helper)
        self.assertIn("SHA-256不一致", str(ctx.exception))
        self.assertFalse(self.helper.exists())

    def test_missing_header_stops(self):
        self.write_bundle(bundle_text(header=False))
        with self.assertRaises(PlanError) as ctx:
            _restore_audio_helper(self.helper)
        self.assertIn("サイズ/SHA-256の記録がありません", str(ctx.exception))
        self.assertFalse(self.helper.exists())

    def test_restore_creates_parent_directory(self):
        # Bundle present but helper path in a not-yet-created subdir is
        # impossible (bundle lives beside the helper), so instead check
        # a fresh bin dir round-trip through a second restore call.
        self.write_bundle(bundle_text())
        self.assertTrue(_restore_audio_helper(self.helper))
        self.assertTrue(_restore_audio_helper(self.helper))
        self.assertEqual(self.helper.read_bytes(), DATA)


if __name__ == "__main__":
    unittest.main()
