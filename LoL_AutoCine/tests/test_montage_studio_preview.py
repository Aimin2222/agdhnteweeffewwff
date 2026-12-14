"""Local unit + synthetic real FFmpeg QA. Windows/LoL/live GPU not exercised."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
import wave

import numpy as np
from montage_studio.planner import Sync, impacts, make_plan, Preferences, PlanError, FPS
from montage_studio.music import analyze_pcm, supplied_beats
from montage_studio.project import prepare, create, scan_rows, revise_plan
from montage_studio.reference import analyze_frames
from montage_studio import media

EVENTS=[
    {"event_id":1,"time":2.0,"killer":"Owner","victim":"Enemy1","assisters":[]},
    {"event_id":2,"time":5.5,"killer":"Owner","victim":"Enemy2","assisters":[]},
    {"event_id":3,"time":6.2,"killer":"Owner","victim":"Enemy3","assisters":[]}]
SYNC=Sync(0.,0.,8.,8.)
BEATS=[x*.5 for x in range(20)]

def plan():
    es=impacts(EVENTS,["Owner"],SYNC,540)
    # Fixture shape is two shots (kill, then double kill).
    # fix63 chains kills within 8s into one scene by default,
    # which would merge this fixture into a single shot and
    # defeat every consumer that films/truncates shot-002;
    # pin the old narrow gap here.  The 8s default itself is
    # covered by the fix63 planner tests.
    return make_plan(es,SYNC,540,BEATS,600,
                     Preferences(group_gap=2.2))

def pulses(rate=11025,sec=10):
    t=np.arange(rate*sec)/rate
    return .13*np.sin(2*np.pi*220*t)+.62*np.sin(2*np.pi*110*t)*np.exp(-(t%.5)*60)

class TestPlanner(unittest.TestCase):
    def test_sync_two_anchors(self):
        s=Sync(30.,5.,90.,65.2)
        self.assertAlmostEqual(s.to_video(60.),35.1)
        self.assertAlmostEqual(s.to_match(35.1),60.)
        with self.assertRaises(PlanError):s.to_video(95.)
    def test_bad_sync(self):
        for args in [(0,0,4,4),(0,0,10,12),(0,0,10,float("nan")),(0,0,10,0)]:
            with self.subTest(args=args),self.assertRaises(PlanError):Sync(*args)
    def test_roles_and_duplicates(self):
        rows=EVENTS+[dict(EVENTS[0]),{"event_id":4,"time":7.1,"killer":"Enemy","victim":"Owner","assisters":[]},
                     {"event_id":5,"time":7.6,"killer":"Ally","victim":"EnemyX","assisters":["Owner"]}]
        r=impacts(rows,["owner"],SYNC,540)
        self.assertEqual([x.role for x in r],["kill","kill","kill","death","assist"])
    def test_original_scanner_shape(self):
        data={"Events":[{"EventName":"GameStart"},
              {"EventName":"ChampionKill","EventID":1,"EventTime":2,"KillerName":"Owner","VictimName":"Enemy","Assisters":[]}]}
        self.assertEqual(scan_rows(data)[0]["killer"],"Owner")
        self.assertEqual(impacts(scan_rows(data),["owner"],SYNC,540)[0].video_frame,120)
    def test_incomplete_existing_scan_hold(self):
        with self.assertRaises(PlanError):
            scan_rows({"complete":False,"events":EVENTS})
        self.assertEqual(scan_rows({"complete":True,"events":EVENTS}),EVENTS)
    def test_plan_exact_beats_and_no_overlap(self):
        p=plan()
        self.assertEqual(len(p["shots"]),2);prev=0;end=0
        for s in p["shots"]:
            self.assertEqual(s["output_start"],prev);self.assertGreaterEqual(s["source_start"],end)
            self.assertIn(s["anchor_output"],p["beat_frames"])
            self.assertEqual(s["output_end"]-s["output_start"],s["source_end"]-s["source_start"])
            for e in s["events"]:self.assertEqual(e["output_frame"],s["output_start"]+e["source_frame"]-s["source_start"])
            prev=s["output_end"];end=s["source_end"]
        self.assertEqual(len(p["shots"][1]["events"]),2)
        self.assertEqual(p["shots"][1]["anchor_event"],"3")
        self.assertEqual(p["omitted_event_ids"],[])
    def test_empty_events_hold(self):
        with self.assertRaises(PlanError):make_plan([],SYNC,540,BEATS,600)
    def test_invalid_beats_hold(self):
        # Beat fallback (2026-12-11, Aimin asked for a fallback):
        # too few beats no longer stops production; shots are made
        # at normal timing with a Japanese warning in the plan.
        p=make_plan(impacts(EVENTS,["Owner"],SYNC,540),SYNC,540,[1,2],600)
        self.assertTrue(p["shots"])
        self.assertTrue(p["warnings"])
        self.assertIn("ビート",p["warnings"][0])
    def test_outside_recorded_range(self):
        with self.assertRaises(PlanError):impacts(EVENTS,["Owner"],SYNC,100)
    def test_death_default_exclusion(self):
        events=EVENTS+[{"event_id":4,"time":7.5,"killer":"Enemy","victim":"Owner","assisters":[]}]
        p=make_plan(impacts(events,["Owner"],SYNC,540),SYNC,540,BEATS,600)
        self.assertNotIn("4",[e["id"] for s in p["shots"] for e in s["events"]])
    def test_partial_plan_scope(self):
        p=plan();s=p["shots"][1]
        r=revise_plan(p,s["output_start"]/FPS+.01,s["output_end"]/FPS,grade=.7,camera_factor=1.4)
        self.assertEqual(r["shots"][0],p["shots"][0])
        self.assertNotEqual(r["shots"][1],p["shots"][1])
        self.assertEqual(r["shots"][1]["grade"],.7)
        self.assertFalse(r["revision"]["rendered"])
        self.assertEqual(r["duration_frames"],p["duration_frames"])
    def test_existing_camera_keyframes_consumption(self):
        from core.camera import CameraPlan
        for s in plan()["shots"]:
            req=s["camera"];keys=tuple(req["scene_keyframes"])
            p=CameraPlan(style=req["style"],kill_time=req["first_event_match_time"],
                         kill_times=tuple(e["match_time"] for e in s["events"]),scene_keyframes=keys)
            self.assertGreaterEqual(len(keys),3)
            for t in np.linspace(req["capture_start_match_time"],req["capture_end_match_time"],40):
                yaw,zoom,fov=p.keyframe_values(t)
                self.assertTrue(-45<=yaw<=45 and -12<=zoom<=12 and -7<=fov<=7)
            self.assertEqual(req["status"],"PLANNED_NOT_CAPTURED")
    def test_modified_plan_rejected(self):
        p=plan();p["shots"][0]["anchor_output"]+=1
        with self.assertRaises(media.MediaError):media._validate_plan(p,540,600)

class TestMusicAndReference(unittest.TestCase):
    def test_synthetic_beat(self):
        m=analyze_pcm(pulses())
        self.assertAlmostEqual(m.bpm,120,delta=2)
        self.assertGreater(m.confidence,.6)
        self.assertGreaterEqual(len(m.beats),16)
        self.assertLess(max(abs(t-round(t/.5)*.5) for t in m.beats),.06)
    def test_silence_hold(self):
        with self.assertRaises(PlanError):analyze_pcm(np.zeros(11025*5))
    def test_beat_map_validation(self):
        self.assertEqual(supplied_beats(BEATS,10).confidence,1.)
        for bad in [[1,2,3,3],[0,.01,1,2],[0,1,2,11]]:
            with self.subTest(bad=bad),self.assertRaises(PlanError):supplied_beats(bad,10)
    def test_reference_cut_candidates(self):
        colors=[(255,0,0),(0,255,0),(0,0,255),(255,255,0),(0,255,255)]
        frames=np.array([np.full((10,16,3),c,dtype=np.uint8) for c in colors for _ in range(8)])
        r=analyze_frames(frames)
        self.assertEqual(r.hard_cut_candidates,4)
        self.assertEqual(r.median_candidate_interval,2.)
        self.assertFalse(r.to_dict()["asset_reuse"])
    def test_reference_static(self):
        r=analyze_frames(np.zeros((12,10,16,3),np.uint8))
        self.assertIsNone(r.median_candidate_interval)
        self.assertEqual(r.hard_cut_candidates,0)
    def test_url_file_rejected(self):
        with self.assertRaises(media.MediaError):media.local_file("https://example.invalid/video.mp4")

@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"requires existing FFmpeg")
class TestRealMedia(unittest.TestCase):
    def test_render_synthetic_1080p60_audio_and_source_preservation(self):
        with tempfile.TemporaryDirectory(prefix="ac montage ") as td:
            d=Path(td);vid=d/"recording.mp4";music=d/"music.wav";events=d/"events.json";out=d/"out.mp4"
            ff,fp=media.tools()
            media.call([ff,"-hide_banner","-v","error","-f","lavfi","-i","testsrc2=size=640x360:rate=60:duration=9",
                        "-f","lavfi","-i","sine=frequency=680:sample_rate=48000:duration=9","-c:v","libx264",
                        "-preset","ultrafast","-threads","3","-c:a","aac","-shortest",vid])
            with wave.open(str(music),"wb") as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(48000)
                w.writeframes((pulses(48000)*32767).astype("<i2").tobytes())
            events.write_text(json.dumps(EVENTS),encoding="utf-8")
            project={"schema":"AC_MONTAGE_PROJECT_V1","recording":str(vid),"music":str(music),
                "events_json":str(events),"player_aliases":["Owner"],"sync":{
                    "match0":0.,"video0":0.,"match1":8.,"video1":8.},"reference":str(vid)}
            digest=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
            hashes={p:digest(p) for p in (vid,music,events)}
            result=create(project,out,ff,fp)
            qa=result["qa"];self.assertTrue(all(qa["checks"].values()))
            self.assertEqual(qa["fps"],60.);self.assertEqual(qa["frames"],result["plan"]["duration_frames"])
            self.assertTrue(qa["source_video"]["scaled_or_padded"])
            self.assertEqual(result["plan"]["reference_analysis"]["status"],"PASS_COARSE_REFERENCE_ANALYSIS")
            self.assertEqual(len(result["plan"]["shots"]),2)
            # Original music and game tone both survive around the shot boundary.
            raw=media.call([ff,"-v","error","-i",out,"-vn","-ac","1","-ar","48000","-f","f32le","-"]).stdout
            x=np.frombuffer(raw,dtype="<f4");cut=result["plan"]["shots"][0]["output_end"]/FPS
            for t in (cut-.20,cut+.04):
                samples=x[int(t*48000):int((t+.15)*48000)];spec=np.abs(np.fft.rfft(samples*np.hanning(len(samples))))
                hz=np.fft.rfftfreq(len(samples),1/48000)
                for f in (220,680):
                    self.assertGreater(spec[np.abs(hz-f)<12].max(),2.,f"missing tone {f}")
            self.assertEqual({p:digest(p) for p in hashes},hashes)
            before=digest(out)
            with self.assertRaises(media.MediaError):create(project,out,ff,fp)
            self.assertEqual(digest(out),before)
            # No live replay, reference assets, or API result claimed.
            self.assertEqual(result["windows_replay_capture"],"NOT_RUN")
            self.assertFalse(result["formal_montage_acceptance"])

if __name__=="__main__":unittest.main()
