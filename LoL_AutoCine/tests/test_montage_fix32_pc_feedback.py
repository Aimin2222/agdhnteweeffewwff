"""PC feedback fixes (2026-12-12 12:23 JST).

1. The 4s lead-in dropped 3 of 4 shots as "material too short to
   protect the kill" even with the full recording present.  A
   short clip must fall back to the full recording, and when no
   material reaches the full protection window the shot is kept
   with a shortened lead-in/out (kill moment in frame).
2. Trajectory sampling progress flooded the log (100+ lines);
   it is thinned to one line per match second.
3. The sequence was POSTed before filming, so the backend's
   baseline acquisition read a sequence-pinned camera
   (cameraMode stayed fps, selectionOffset 0), fell back to the
   manual top camera and filming stopped.  The proxy now POSTs
   only when the director's first pose write arrives while
   playing, clears on pause, and a sequence take that fails
   validation is retaken conventionally instead of stopping.

Synthetic fixtures only (no real player names).
"""
import copy
import json
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from core.scanner import ScanResult
from montage_studio import media
from montage_studio.dor_clips import apply_clip_sources
from montage_studio.live_capture import Backend, capture_shots
from montage_studio.planner import FPS
from montage_studio.sequence_capture import (
    SequenceApiProxy, sample_target_trajectory)
from test_montage_studio_preview import EVENTS
from test_montage_truncate_export import FakeAPI, FakeSource, OPTS, hand_plan


def virtual_plan(kill_times):
    shots = []
    cursor = 0
    for i, t in enumerate(kill_times):
        # 4s lead-in / 1s tail, like the current planner.
        start = int((t - 4.0) * FPS)
        end = int((t + 1.0) * FPS)
        shots.append({
            "shot_id": f"shot-{i + 1:03d}",
            "source_start": start, "source_end": end,
            "output_start": cursor,
            "output_end": cursor + end - start,
            "anchor_event": str(i + 1),
            "anchor_output": cursor + int(t * FPS) - start,
            "events": [{"id": str(i + 1), "role": "kill",
                        "match_time": t,
                        "source_frame": int(t * FPS),
                        "output_frame": cursor + int(t * FPS) - start}],
            "camera": {}, "grade": 0.3})
        cursor += end - start
    return {"schema": "AC_MONTAGE_PLAN_V1", "fps": FPS, "shots": shots,
            "duration_frames": cursor, "beat_frames": [], "warnings": []}


def clip(filename, start, end, event_ids):
    return {"filename": filename, "path": f"/x/{filename}",
            "event_type": "Kill", "rec_offset": start,
            "clip_end": end, "start_match": start,
            "sync_basis": "offsetSec", "event_ids": event_ids,
            "file_exists": True, "duration": end - start}


class ShortMaterialTests(unittest.TestCase):
    def test_short_clip_falls_back_to_full_recording(self):
        # Clip starts 0.8s before the kill (cannot protect the
        # 1.2s lead-in); the full recording can, so it is used
        # and the shot survives with its full lead-in.
        plan = virtual_plan([100.0])
        spec = {
            "clips": [clip("a.mp4", 99.2, 102.0, [1])],
            "full": {"path": "/x/full.mp4", "offset": 10.0,
                     "match_lo": 0.0, "match_hi": 400.0},
            "assignments": {"1": {"state": "clip_main", "clip": "a.mp4"}},
        }
        dropped = apply_clip_sources(plan, spec)
        self.assertEqual(dropped, [])
        self.assertEqual(len(plan["shots"]), 1)
        shot = plan["shots"][0]
        self.assertEqual(shot["source_kind"], "full")
        self.assertEqual(shot["source_end"] - shot["source_start"],
                         int(5.0 * FPS))

    def test_short_clip_without_full_keeps_shortened_shot(self):
        # No full recording and the clip cannot protect the kill:
        # keep the shot with a shortened lead-in instead of
        # dropping it; the kill moment stays in frame.
        plan = virtual_plan([100.0])
        spec = {
            "clips": [clip("a.mp4", 99.2, 100.8, [1])],
            "full": None,
            "assignments": {"1": {"state": "clip_main", "clip": "a.mp4"}},
        }
        dropped = apply_clip_sources(plan, spec)
        self.assertEqual(dropped, [])
        self.assertEqual(len(plan["shots"]), 1)
        shot = plan["shots"][0]
        self.assertEqual(shot["source_kind"], "clip")
        event = shot["events"][0]
        self.assertLess(shot["output_start"], event["output_frame"])
        self.assertLess(event["output_frame"], shot["output_end"])
        self.assertTrue(any("短くして残しました" in w
                            for w in plan["warnings"]))

    def test_material_without_kill_moment_still_drops(self):
        plan = virtual_plan([100.0, 200.0])
        spec = {
            "clips": [clip("a.mp4", 95.0, 105.0, [1]),
                      clip("b.mp4", 190.0, 199.0, [2])],
            "full": None,
            "assignments": {"1": {"state": "clip_main", "clip": "a.mp4"},
                            "2": {"state": "clip_main", "clip": "b.mp4"}},
        }
        dropped = apply_clip_sources(plan, spec)
        self.assertEqual(dropped, ["shot-002"])
        self.assertEqual(len(plan["shots"]), 1)


class SamplingProgressTests(unittest.TestCase):
    def test_progress_thinned_to_one_per_second(self):
        class Api:
            def __init__(self):
                self.t = 100.0

            def seek(self, t):
                self.t = t

            def set_playback(self, **kw):
                pass

            def playback(self):
                self.t = round(self.t + 0.1, 6)
                return {"time": self.t, "paused": False, "speed": 1.0}

            def render(self):
                return {"cameraPosition": {"x": self.t * 100.0,
                                           "y": 0.0, "z": 0.0},
                        "selectionOffset": {"x": 0.0, "y": 0.0, "z": 0.0}}

        progress = []
        samples = sample_target_trajectory(
            Api(), 100.0, 108.0, progress=progress.append,
            poll_interval=0)
        self.assertGreater(len(samples), 70)
        # ~1 line per match second plus the final line, not 80+.
        self.assertLessEqual(len(progress), 10)
        self.assertTrue(progress[-1].endswith("108.0s"))


class FakeSequenceApi:
    def __init__(self):
        self.render_calls = []
        self.playback_calls = []
        self.post_calls = []

    def set_render(self, **kw):
        self.render_calls.append(kw)

    def set_playback(self, **kw):
        self.playback_calls.append(kw)

    def render(self):
        return {"cameraMode": "top", "selectionName": "Synthetic"}

    def post(self, path, body):
        self.post_calls.append((path, body))
        return {"ok": True}


class ProxySequenceTimingTests(unittest.TestCase):
    def test_sequence_posted_only_after_baseline(self):
        api = FakeSequenceApi()
        sequence = {"cameraPosition": [{"time": 0.0}]}
        proxy = SequenceApiProxy(api, sequence)
        # Baseline acquisition while paused: pose writes and
        # render reads pass through with no sequence live.
        proxy.set_render(selectionName="Synthetic", cameraMode="top",
                         cameraAttached=True)
        self.assertEqual(proxy.render()["cameraMode"], "top")
        proxy.set_render(selectionName="Synthetic", cameraMode="fps",
                         cameraAttached=True)
        self.assertEqual(api.post_calls, [])
        self.assertFalse(proxy.sequence_active)
        # A preview play with no director pose writes must not
        # post the sequence either.
        proxy.set_playback(paused=False)
        proxy.set_playback(paused=True)
        self.assertEqual(api.post_calls, [])
        # Filming: first director pose write while playing posts
        # the sequence and is suppressed.
        proxy.set_playback(paused=False)
        proxy.set_render(selectionOffset={"x": 1, "y": 2, "z": 3})
        self.assertEqual(api.post_calls,
                         [("/replay/sequence", sequence)])
        self.assertTrue(proxy.sequence_active)
        self.assertEqual(proxy.suppressed_writes, 1)
        proxy.set_render(selectionOffset={"x": 4, "y": 5, "z": 6})
        self.assertEqual(len(api.post_calls), 1)  # no re-post
        self.assertEqual(proxy.suppressed_writes, 2)
        # Pause clears it so paused baseline reads are clean;
        # resuming re-posts before playback restarts.
        proxy.set_playback(paused=True)
        self.assertEqual(api.post_calls[-1], ("/replay/sequence", {}))
        self.assertFalse(proxy.sequence_active)
        proxy.set_playback(paused=False)
        self.assertEqual(api.post_calls[-1],
                         ("/replay/sequence", sequence))
        self.assertEqual(proxy.sequence_posts, 2)


class SequenceValidationFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ff, cls.fp = media.tools()

    def _write_take(self, raw, start, end, kills, fell_back):
        n = round((end - start) * 60)
        media.call([self.ff, "-y", "-v", "error", "-f", "lavfi",
                    "-i", f"testsrc=size=640x360:rate=60:duration={n / 60}",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-threads", "3", raw])
        wav = raw.with_suffix(".wav")
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(b"\x00\x00" * 48000 * (int(end - start) + 2))
        return SimpleNamespace(
            rig=SimpleNamespace(
                mode="top" if fell_back else "fps",
                fell_back=fell_back, third=not fell_back),
            duration=n / 60, cam_errors=0,
            qa_event_times=[(k.time - start, k.time - start + .42)
                            for k in kills],
            audio_path=wav, audio_offset=.04)

    def test_sequence_take_failing_validation_retakes_conventional(self):
        conventional_calls = []

        def record(api, src, player, tpl, start, end, kills,
                   raw, stop, progress, audio_factory):
            conventional_calls.append(raw.name)
            return self._write_take(raw, start, end, kills,
                                    fell_back=False)

        def fake_sequence(api, backend, source, player, tpl, req, raw,
                          stop, progress):
            # shot-001's sequence take fell back to the manual top
            # camera (the PC failure); shot-002 films fine.
            fell_back = req.shot_id == "shot-001"
            take = self._write_take(raw, req.start, req.end,
                                    list(req.kills), fell_back)
            return take, {"mode": "sequence", "unverified": True}

        api = FakeAPI()

        def scan(api_, player, **kw):
            api_.pb["time"] = 8.5
            return ScanResult(3, [], 9.0, True, copy.deepcopy(EVENTS))

        backend = Backend(api, FakeSource, scan, lambda x: x, record,
                          lambda p: None)
        plan = hand_plan()
        log = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            replay = root / "match.rofl"
            replay.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
            events = root / "events.json"
            events.write_text(json.dumps(
                {"complete": True, "length": 9, "events": EVENTS}),
                encoding="utf-8")
            project = {"replay": str(replay),
                       "events_json": str(events),
                       "player_aliases": ["Owner"]}
            with patch("montage_studio.live_capture."
                       "_record_with_sequence", fake_sequence):
                results = capture_shots(
                    project, plan, OPTS, root, self.ff, self.fp,
                    backend=backend, progress=log.append)
        self.assertEqual(sorted(results), ["shot-001", "shot-002"])
        self.assertEqual(conventional_calls, ["shot-001-capture.mp4"])
        self.assertNotIn("truncation", plan)
        self.assertEqual(
            results["shot-001"]["qa"]["sequence_camera"]["mode"],
            "conventional_fallback")
        self.assertTrue(any("従来方式で撮り直します" in m for m in log))


if __name__ == "__main__":
    unittest.main()
