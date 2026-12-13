"""fix45: music-only reuse robustness + black-frame HOLD fix.

1403 PC log: music-only remake fell back to a full production
("素材は既存のローカル通常ファイル...") and the replay-only
version died on "segment sustained black frame HOLD" although
normal/multi-angle finished.  Synthetic data only.
"""
import json
import shutil
import tempfile
import unittest
import wave
from pathlib import Path

from montage_studio import media
from montage_studio.production import (
    _app_fingerprint, _music_only_parent, _snapshot, produce)
from montage_studio.production_render import (
    _black_intervals, verify_segment)
from test_montage_studio_preview import BEATS, EVENTS, pulses


class SnapshotAndParentTests(unittest.TestCase):
    def test_snapshot_keeps_hp_bars(self):
        # fix42 added the checkbox but _snapshot dropped the key,
        # so hp_bars=True never reached capture.
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp) / "m.wav"
            music.write_bytes(b"x")
            snap = _snapshot({"music": str(music), "hp_bars": True})
            self.assertIs(snap["hp_bars"], True)

    def test_parent_without_hp_bars_matches_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "20260101-0000_Test_montage.autocine"
            root.mkdir()
            project = {"recording": "/x/rec.mp4",
                       "music": "/x/old.mp3", "input_mode": "both"}
            (root / "manifest.json").write_text(json.dumps({
                "project": project,
                # fix55: reuse requires the current app stamp.
                "app_fingerprint": _app_fingerprint(),
                "direction": {"effects_mode": "auto",
                              "requested": {"callout": True}}}),
                encoding="utf-8")
            out = Path(tmp) / "20260101-0100_Test_montage.mp4"
            new = dict(project, music="/x/new.mp3", hp_bars=False)
            self.assertEqual(
                _music_only_parent(out, new, None, True, True, None),
                root / "manifest.json")
            # Explicitly turning HP bars on is a real change.
            changed = dict(new, hp_bars=True)
            self.assertIsNone(_music_only_parent(
                out, changed, None, True, True, None))

    def test_local_file_error_names_the_path(self):
        with self.assertRaises(media.MediaError) as ctx:
            media.local_file("/no/such/file-xyz.mp4")
        self.assertIn("file-xyz.mp4", str(ctx.exception))

    def test_black_intervals_parse(self):
        log = ("[blackdetect @ 0x1] black_start:0 black_end:0.5 "
               "black_duration:0.5\n"
               "[blackdetect @ 0x1] black_start:3.2 black_end:4 "
               "black_duration:0.8\n")
        self.assertEqual(_black_intervals(log),
                         [(0.0, 0.5), (3.2, 4.0)])


@unittest.skipUnless(shutil.which("ffmpeg")
                     and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class BlackSegmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        cls.ff, cls.fp = media.tools()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _segment(self, name, parts):
        """parts: [(colour, seconds)] -> 1920x1080/60 segment."""
        inputs, filters = [], []
        for i, (colour, seconds) in enumerate(parts):
            inputs += ["-f", "lavfi", "-i",
                       f"color=c={colour}:size=1920x1080"
                       f":rate=60:duration={seconds}"]
            filters.append(f"[{i}:v]format=yuv420p[v{i}]")
        total = sum(s for _c, s in parts)
        inputs += ["-f", "lavfi", "-i",
                   f"sine=frequency=440:sample_rate=48000"
                   f":duration={total}"]
        joined = "".join(f"[v{i}]" for i in range(len(parts)))
        filters.append(
            f"{joined}concat=n={len(parts)}:v=1:a=0[outv]")
        path = self.root / name
        media.call([self.ff, "-v", "error", *inputs,
                    "-filter_complex", ";".join(filters),
                    "-map", "[outv]", "-map", f"{len(parts)}:a",
                    "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2",
                    path])
        return path, int(total * 60)

    def test_black_at_finale_edge_is_allowed(self):
        path, frames = self._segment(
            "edge.mov", [("gray", 1.5), ("black", 0.5)])
        qa = verify_segment(path, frames, self.ff, self.fp)
        self.assertTrue(qa["black_detected"])
        self.assertTrue(qa["black_edge_intervals"])

    def test_black_in_middle_still_holds(self):
        path, frames = self._segment(
            "middle.mov",
            [("gray", 2.0), ("black", 0.6), ("gray", 2.0)])
        with self.assertRaises(media.MediaError) as ctx:
            verify_segment(path, frames, self.ff, self.fp)
        self.assertIn("sustained black", str(ctx.exception))


@unittest.skipUnless(shutil.which("ffmpeg")
                     and shutil.which("ffprobe"),
                     "requires existing FFmpeg")
class MusicOnlyReuseTests(unittest.TestCase):
    def test_reuse_survives_moved_output_and_deleted_old_music(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ff, fp = media.tools()
            video = root / "recording.mp4"
            music = root / "music.wav"
            events = root / "events.json"
            media.call([ff, "-v", "error", "-f", "lavfi", "-i",
                        "testsrc2=size=640x360:rate=60:duration=9",
                        "-f", "lavfi", "-i",
                        "sine=frequency=680:sample_rate=48000"
                        ":duration=9",
                        "-c:v", "libx264", "-preset", "ultrafast",
                        "-threads", "3", "-c:a", "aac",
                        "-shortest", video])
            for path, freq in ((music, 220),):
                with wave.open(str(path), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(48000)
                    w.writeframes(
                        (pulses(48000) * 32767).astype("<i2").tobytes())
            events.write_text(json.dumps(
                {"complete": True, "length": 9, "events": EVENTS}),
                encoding="utf-8")
            project = {
                "schema": "AC_MONTAGE_PROJECT_V1",
                "recording": str(video), "music": str(music),
                "events_json": str(events),
                "player_aliases": ["Owner"],
                "sync": dict(match0=0, video0=0, match1=8, video1=8),
                "beats": BEATS, "music_duration": 10}
            first = produce(project, root / "first.mp4", ff, fp)
            self.assertEqual(first["status"],
                             "PASS_LOCAL_MEDIA_CANDIDATE")
            # The user moved the previous MP4 away and replaced
            # the track: reuse must not need either old file.
            (root / "first.mp4").unlink()
            music.unlink()
            new_music = root / "music2.wav"
            with wave.open(str(new_music), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(48000)
                w.writeframes(
                    (pulses(48000) * 20000).astype("<i2").tobytes())
            second = produce(dict(project, music=str(new_music),
                                  hp_bars=False),
                             root / "second.mp4", ff, fp)
            self.assertTrue(second.get("music_only_remake"))
            self.assertEqual(second["qa"]["reused_segments"],
                             second["qa"]["segment_count"])
            self.assertTrue(all(second["qa"]["checks"].values()))


if __name__ == "__main__":
    unittest.main()
