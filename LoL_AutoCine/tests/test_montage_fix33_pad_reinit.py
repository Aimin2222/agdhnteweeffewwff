"""fix33: FFmpeg pad reinitialization failure (PC 2026-12-12).

The finale zoom-out fed a per-frame shrinking scale into pad;
some FFmpeg builds abort with "Frame size or format changed
without filter graph reinitialization" (Parsed_pad).  The
shrink now overlays on a fixed black canvas, and every pad in
the app sits behind an exact/bounding scale with SAR and pixel
format pinned (setsar=1,format=yuv420p) plus pad eval=frame.

Synthetic media only.
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from montage_studio import media, production_render
from montage_studio.production_render import (
    NORMALIZE, NORMALIZE_DRAFT, NORMALIZE_DRAFT_VERTICAL,
    NORMALIZE_VERTICAL, effect_filter, render_segment)

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

FINALE_SHOT = {"shot_id": "shot-004", "output_start": 0,
               "output_end": 240, "anchor_output": 120,
               "finale_tail": True,
               "events": [{"output_frame": 120, "role": "kill"}]}


def _run(args):
    subprocess.run(args, check=True, capture_output=True, text=True)


@unittest.skipUnless(FFMPEG, "ffmpeg required")
class PadGraphStringTests(unittest.TestCase):
    def test_every_pad_has_pinned_sar_format_before_it(self):
        chains = [NORMALIZE, NORMALIZE_DRAFT, NORMALIZE_VERTICAL,
                  NORMALIZE_DRAFT_VERTICAL,
                  effect_filter({"style": "clean", "grade": 0.,
                                 "accent": 0.}, FINALE_SHOT)]
        for chain in chains:
            for part in chain.split(";"):
                if "pad=" in part and "tpad=" not in part:
                    before = part.split("pad=")[0]
                    self.assertIn("setsar=1", before, chain)
                    self.assertIn("format=yuv420p", before, chain)
                    self.assertIn("eval=frame", part, chain)

    def test_finale_shrink_no_longer_feeds_pad(self):
        vf = effect_filter({"style": "clean", "grade": 0.,
                            "accent": 0.}, FINALE_SHOT)
        # Shrinking foreground is overlaid on a fixed canvas;
        # the only pad is in the fixed-size background branch.
        self.assertIn("overlay=x='(W-w)/2':y='(H-h)/2':eval=frame", vf)
        self.assertIn("[finfg]scale=w='trunc(1920*", vf)
        fg_branch = vf.split(";[finfg]")[1].split("[finshrunk]")[0]
        self.assertNotIn("pad=", fg_branch)
        self.assertIn("fade=t=out", vf)


@unittest.skipUnless(FFMPEG and FFPROBE, "ffmpeg/ffprobe required")
class PadRenderTests(unittest.TestCase):
    def test_finale_zoom_out_renders_fixed_size_with_border(self):
        vf = effect_filter({"style": "clean", "grade": 0.,
                            "accent": 0.}, FINALE_SHOT,
                           size=(640, 360))
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "finale.mp4"
            _run([FFMPEG, "-hide_banner", "-v", "error", "-y",
                  "-f", "lavfi", "-i",
                  "testsrc2=size=640x360:rate=60:duration=4",
                  "-filter_complex", f"[0:v]{vf}[outv]",
                  "-map", "[outv]", "-frames:v", "240",
                  "-c:v", "libx264", "-preset", "veryfast",
                  "-pix_fmt", "yuv420p", str(out)])
            probe = media.probe(str(out), FFPROBE, count=True)
            v = media.stream(probe, "video")
            self.assertEqual((v["width"], v["height"]), (640, 360))
            self.assertEqual(int(v["nb_read_frames"]), 240)
            # Last frame: black border from the pull-back.
            # Corner pixel mean must be near black (fade too).
            raw = subprocess.run(
                [FFMPEG, "-hide_banner", "-v", "error",
                 "-sseof", "-0.1", "-i", str(out),
                 "-frames:v", "1", "-vf", "crop=32:32:0:0",
                 "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                check=True, capture_output=True).stdout
            self.assertTrue(raw)
            self.assertLess(sum(raw) / len(raw), 16)

    def test_changing_input_size_through_normalize(self):
        # Input whose coded size changes mid-stream (eval scale)
        # must survive the normalize pad chain.
        graph = ("[0:v]scale=w='640-160*clip(t/2,0,1)':"
                 "h='360-90*clip(t/2,0,1)':eval=frame,"
                 + NORMALIZE_DRAFT + "[outv]")
        _run([FFMPEG, "-hide_banner", "-v", "error", "-y",
              "-f", "lavfi", "-i",
              "testsrc2=size=640x360:rate=60:duration=2",
              "-filter_complex", graph, "-map", "[outv]",
              "-frames:v", "120", "-f", "null", "-"])

    def test_render_segment_finale_draft(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.mp4"
            _run([FFMPEG, "-hide_banner", "-v", "error", "-y",
                  "-f", "lavfi", "-i",
                  "testsrc2=size=640x360:rate=60:duration=4",
                  "-f", "lavfi", "-i",
                  "sine=frequency=440:sample_rate=48000:duration=4",
                  "-shortest", "-c:v", "libx264",
                  "-preset", "veryfast", "-pix_fmt", "yuv420p",
                  "-c:a", "aac", str(src)])
            shot = dict(FINALE_SHOT, source_start=0)
            dst = Path(td) / "seg.mp4"
            render_segment(str(src), shot, str(dst), FFMPEG,
                           {"style": "clean", "grade": 0.,
                            "accent": 0.}, draft=True)
            probe = media.probe(str(dst), FFPROBE, count=True)
            v = media.stream(probe, "video")
            self.assertEqual((v["width"], v["height"]), (960, 540))
            self.assertEqual(int(v["nb_read_frames"]), 240)


if __name__ == "__main__":
    unittest.main()
