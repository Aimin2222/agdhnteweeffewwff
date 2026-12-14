"""fix58: game-recording QA status must pass capture verification."""
import tempfile
import unittest
from pathlib import Path

from montage_studio import production
from montage_studio.planner import PlanError


def _entries(root, status):
    (root / "shot-001-capture.mp4").write_bytes(b"video-bytes")
    (root / "shot-001-capture.wav").write_bytes(b"audio-bytes")
    raw = {"shot-001": {"video": "shot-001-capture.mp4",
                        "audio": "shot-001-capture.wav",
                        "qa": {"status": status}}}
    return production._capture_record(root, raw)


class CaptureQaStatusTest(unittest.TestCase):
    def test_game_recording_status_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries = _entries(root, "PASS_GAME_RECORDING_MEASUREMENT_ONLY")
            production._verify_capture_entries(root, entries, ["shot-001"])

    def test_conventional_status_still_passes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries = _entries(root, "PASS_CAPTURE_MEASUREMENT_ONLY")
            production._verify_capture_entries(root, entries, ["shot-001"])

    def test_unknown_status_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries = _entries(root, "PASS_SOMETHING_ELSE")
            with self.assertRaises(PlanError):
                production._verify_capture_entries(
                    root, entries, ["shot-001"])

    def test_tampered_file_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries = _entries(root, "PASS_GAME_RECORDING_MEASUREMENT_ONLY")
            (root / "shot-001-capture.mp4").write_bytes(b"changed")
            with self.assertRaises(PlanError):
                production._verify_capture_entries(
                    root, entries, ["shot-001"])


if __name__ == "__main__":
    unittest.main()
