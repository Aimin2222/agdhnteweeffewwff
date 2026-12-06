"""Studio production tests: offline contracts and real synthetic media."""
from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import wave
import numpy as np

from montage_studio import media
from montage_studio.direction import choose_direction, rules, validate_style, revision_range
from montage_studio.live_capture import match_scan, validate_take, validate_capture_options, capture_shots, collect_event_export, Backend, _camera_snapshot, _prepare_camera, _restore, _playback_snapshot
from montage_studio.desktop import effective_scope, fresh_output
from montage_studio.planner import PlanError
from montage_studio.production import produce, revise, _sha, _json_read, production_lock
from montage_studio.production_render import cutaway_ranges, render_checked, verify_segment
from montage_studio.capture_bridge import draft_handoff
from core.players import Player
from core.scanner import ScanResult
from test_montage_studio_preview import EVENTS, SYNC, BEATS, plan, pulses


class DirectionTests(unittest.TestCase):
    def test_rules_and_limits(self):
        self.assertEqual(rules("ゴリゴリで疾走感")["style"],"impact")
        self.assertEqual(rules("ゴリゴリじゃなく控えめ")["style"],"clean")
        self.assertEqual(rules("","cinematic")["style"],"cinematic")
        for bad in ({"style":"shell","grade":0,"accent":0},{"style":"clean","grade":False,"accent":0},
                    {"style":"impact","grade":float("nan"),"accent":0},{"style":"clean","grade":0,"accent":0,"path":"x"}):
            with self.subTest(bad=bad),self.assertRaises(PlanError):validate_style(bad)
    def test_natural_revision_scope_and_reference_direction(self):
        self.assertEqual(revision_range("最初の30秒を高級感ある演出に"),(0.,30.))
        self.assertEqual(revision_range("0:10〜0:20を派手に"),(10.,20.))
        self.assertEqual(revision_range("10秒から20秒"),(10.,20.))
        self.assertAlmostEqual(revision_range("1:20のカメラを派手に")[0],80.)
        self.assertIsNone(revision_range("全体を派手に"))
        with self.assertRaises(PlanError):revision_range("1:80を修正")
        with self.assertRaises(PlanError):revision_range("0:10と0:20")
        self.assertEqual(choose_direction(summary={"reference_median_cut_interval":.8})[0]["style"],"impact")

    def test_model_uses_only_explicit_local_single_structured_call(self):
        calls=[]
        def request(method,path,body=None,timeout=5):
            calls.append((method,path,body))
            if path=="/api/tags":
                return {"models":[{"name":"qwen3:4b","model":"qwen3:4b","size":2000000000,
                        "digest":"a"*64,"details":{"format":"gguf"}}]}
            if path=="/api/ps":return {"models":[]}
            if path=="/api/generate":
                return {"done":True,"model":"qwen3:4b","response":json.dumps({"style":"impact","grade":.4,"accent":.7})}
            raise AssertionError(path)
        style,info=choose_direction("派手に",model="qwen3:4b",request=request)
        self.assertEqual(info["provider"],"OLLAMA")
        self.assertTrue(info["unloaded_readback"])
        self.assertEqual([p for _,p,_ in calls],["/api/tags","/api/ps","/api/generate","/api/ps"])
        self.assertEqual(calls[2][2]["keep_alive"],0)
        self.assertEqual(style["style"],"impact")
    def test_no_model_or_cloud_or_invalid_reply(self):
        def forbid(*args,**kw):raise AssertionError("unexpected API")
        self.assertEqual(choose_direction(request=forbid)[1]["provider"],"RULES")
        with self.assertRaises(PlanError):choose_direction(model="cloud:latest",request=forbid)
        def request(method,path,body=None,timeout=5):
            if path=="/api/tags":return {"models":[{"name":"qwen3:4b","model":"qwen3:4b","size":1,"digest":"a"*64,"details":{"format":"gguf"}}]}
            if path=="/api/ps":return {"models":[]}
            return {"done":True,"model":"qwen3:4b","response":'{"style":"impact","grade":2,"accent":0}'}
        self.assertEqual(choose_direction(model="qwen3:4b",request=request)[1]["provider"],"RULES")
    def test_running_model_prevents_generation(self):
        def request(method,path,body=None,timeout=5):
            if path=="/api/tags":return {"models":[{"name":"qwen3:4b","model":"qwen3:4b","size":1,"digest":"a"*64,"details":{"format":"gguf"}}]}
            if path=="/api/ps":return {"models":[{"name":"other"}]}
            raise AssertionError("must not generate")
        with self.assertRaises(PlanError):choose_direction(model="qwen3:4b",request=request)


class CaptureContracts(unittest.TestCase):
    def test_match_scan_requires_all_events_and_identity(self):
        scan=ScanResult(3,[],9.,True,copy.deepcopy(EVENTS))
        export={"complete":True,"length":9}
        match_scan(export,EVENTS,scan)
        for other in (ScanResult(2,[],9.,True,EVENTS[:-1]),ScanResult(3,[],8.,True,EVENTS),
                      ScanResult(3,[],9.,False,EVENTS)):
            with self.assertRaises(PlanError):match_scan(export,EVENTS,other)
    def test_explicit_capture_confirmation(self):
        with self.assertRaises(PlanError):validate_capture_options({"scope":"all","confirmed_same_replay":True,
            "confirmed_exclusive":False,"approved":{"BLUE":["third"]}})
        self.assertIsNone(validate_capture_options(None))
    def test_collect_event_export_no_camera_and_restore_playing(self):
        roster=[Player(0,"Owner","Owner#X","","Ahri","ORDER",selection_name="Ahri")]+[
            Player(i,f"P{i}",f"P{i}#X","",f"C{i}","CHAOS",selection_name=f"C{i}") for i in range(1,10)]
        opts={"scope":"scan","confirmed_same_replay":True,"confirmed_exclusive":True,"approved":{}}
        for initial in ({"paused":False,"speed":2.},{"paused":True,"speed":.5}):
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as td:
                pb={"time":1.0,"length":9.0,"seeking":False,**initial}
                original=copy.deepcopy(pb);closed=[]
                def seek(t):pb["time"]=t;return t
                def forbid(*a,**kw):raise AssertionError("scan mode must not access camera or record")
                api=SimpleNamespace(playback=lambda:copy.deepcopy(pb),render=forbid,playerlist=lambda:roster,
                    set_playback=lambda **kw:pb.update(kw),set_render=forbid,
                    seek=seek,close=lambda:closed.append(True))
                def scan(api,p,**kw):
                    self.assertTrue(pb["paused"]);self.assertEqual(pb["speed"],1.)
                    pb.update(time=8.,paused=True,speed=1.)
                    return ScanResult(3,[],9.,True,EVENTS)
                backend=Backend(api,forbid,scan,lambda x:x,forbid,forbid)
                root=Path(td);replay=root/"a.rofl";replay.write_bytes(b"fixture")
                dest=root/"events.json"
                result=collect_event_export({"replay":str(replay),"player_aliases":["Owner"]},opts,dest,backend=backend)
                self.assertEqual(result["identity"],"OWNER_CONFIRMED_NOT_INDEPENDENTLY_VERIFIED")
                self.assertEqual(result["camera_control"],"NOT_USED_SCAN_ONLY")
                self.assertTrue(result["complete"])
                self.assertEqual(_json_read(dest)["events"],EVENTS)
                self.assertEqual(pb,original);self.assertEqual(len(closed),1)

    def test_scan_failure_and_restore_failure_no_export(self):
        roster=[Player(i,f"P{i}",f"P{i}#X","",f"C{i}","ORDER",selection_name=f"C{i}") for i in range(10)]
        for broken_restore in (False,True):
            with self.subTest(broken_restore=broken_restore),tempfile.TemporaryDirectory() as td:
                pb={"time":1.,"length":9.,"paused":False,"speed":2.,"seeking":False}
                old=copy.deepcopy(pb);closed=[]
                def seek(t):
                    if broken_restore:return t+2
                    pb["time"]=t;return t
                def forbid(*a,**kw):raise AssertionError("camera/record forbidden")
                def scan(api,p,**kw):
                    pb["time"]=8.
                    return ScanResult(3,[],9.,False,EVENTS)
                api=SimpleNamespace(playback=lambda:copy.deepcopy(pb),render=forbid,playerlist=lambda:roster,
                    set_playback=lambda **kw:pb.update(kw),set_render=forbid,seek=seek,close=lambda:closed.append(True))
                b=Backend(api,forbid,scan,lambda x:x,forbid,forbid)
                r=Path(td)/"match.rofl";r.write_bytes(b"x");out=r.with_suffix(".json")
                opts={"scope":"scan","confirmed_same_replay":True,"confirmed_exclusive":True,"approved":{}}
                with self.assertRaisesRegex(PlanError,"RESTORE_HOLD" if broken_restore else "イベント取得未完了"):
                    collect_event_export({"replay":str(r),"player_aliases":["P0"]},opts,out,backend=b)
                self.assertFalse(out.exists());self.assertEqual(closed,[True])
                if not broken_restore:self.assertEqual(pb,old)

    def test_auto_camera_and_restore_free_and_attached(self):
        player=Player(0,"Owner","Owner#X","","Ahri","ORDER",selection_name="Ahri")
        for attached in (False,True):
            with self.subTest(attached=attached):
                pb={"time":1.,"length":9.,"paused":True,"speed":.5,"seeking":False}
                state={"selectionName":"Other" if attached else "","cameraMode":"fps","cameraAttached":attached,
                       "selectionOffset":{"x":3.,"y":4.,"z":5.},"cameraRotation":{"x":1.,"y":12.,"z":0.},"fieldOfView":47.}
                if not attached:state["cameraPosition"]={"x":100.,"y":200.,"z":300.}
                old=copy.deepcopy(state);old_pb=copy.deepcopy(pb)
                def seek(t):pb["time"]=t;return t
                api=SimpleNamespace(playback=lambda:copy.deepcopy(pb),render=lambda:copy.deepcopy(state),
                    set_playback=lambda **kw:pb.update(kw),set_render=lambda **kw:state.update(kw),seek=seek)
                snapshot=_playback_snapshot(api);camera=_camera_snapshot(api)
                _prepare_camera(api,player)
                self.assertEqual(state["selectionName"],"Ahri")
                self.assertEqual(state["cameraMode"],"top")
                self.assertTrue(state["cameraAttached"])
                if not attached:state["cameraPosition"]={"x":400.,"y":500.,"z":600.}
                _restore(api,snapshot,camera=camera,identity_ok=lambda:True)
                self.assertEqual(state,old);self.assertEqual(pb,old_pb)
                with self.assertRaisesRegex(PlanError,"リプレイ変更"):
                    _restore(api,snapshot,camera=camera,identity_ok=lambda:False)
                state["cameraMode"]="unknown"
                with self.assertRaises(PlanError):_camera_snapshot(api)

    def test_camera_prepare_readback_hold(self):
        p=Player(0,"Owner","Owner#X","","Ahri","ORDER",selection_name="Ahri")
        api=SimpleNamespace(set_render=lambda **kw:None,render=lambda:{"cameraMode":"fps"})
        with self.assertRaisesRegex(PlanError,"自動カメラ準備"): _prepare_camera(api,p)

    def test_auto_scope_and_no_overwrite_output(self):
        self.assertEqual(effective_scope("auto",{"replay":"match.rofl"}),"scan")
        self.assertEqual(effective_scope("auto",{"replay":"match.rofl","events_json":"events.json"}),"off")
        self.assertEqual(effective_scope("auto",{"replay":"match.rofl"},revision=True),"off")
        self.assertEqual(effective_scope("first",{}),"first")
        with tempfile.TemporaryDirectory() as td:
            src=Path(td)/"video.mp4";src.write_bytes(b"original")
            out=Path(fresh_output("",str(src)))
            self.assertEqual(out.name,"video-montage.mp4");self.assertFalse(out.exists())
            out.write_bytes(b"old")
            new=Path(fresh_output(str(out),str(src)))
            self.assertNotEqual(new,out);self.assertFalse(new.exists())
            new.with_suffix(".autocine").mkdir()
            newer=Path(fresh_output(str(new),str(src)))
            self.assertNotEqual(newer,new);self.assertFalse(newer.exists())
            self.assertEqual(out.read_bytes(),b"old");self.assertEqual(src.read_bytes(),b"original")

    def test_production_lock_does_not_remove_foreign_marker(self):
        with tempfile.TemporaryDirectory() as td,patch("montage_studio.production.tempfile.gettempdir",return_value=td):
            marker=Path(td)/"AutoCine-Montage-Studio-production.lock"
            with production_lock():
                self.assertTrue(marker.exists())
                with self.assertRaises(PlanError):
                    with production_lock():pass
            self.assertFalse(marker.exists())
            marker.write_text("foreign")
            with self.assertRaises(PlanError):
                with production_lock():pass
            self.assertEqual(marker.read_text(),"foreign")

    def test_protected_events_not_cut_away(self):
        for s in plan()["shots"]:
            for start,end in cutaway_ranges(s):
                self.assertGreaterEqual(end-start,12)
                for e in s["events"]:
                    t=e["output_frame"]-s["output_start"]
                    self.assertFalse(start<=t<end)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"),"requires existing FFmpeg")
class RealProductionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp=tempfile.TemporaryDirectory(prefix="ac production ")
        cls.root=Path(cls.tmp.name);cls.ff,cls.fp=media.tools()
        cls.video=cls.root/"recording.mp4";cls.music=cls.root/"music.wav";cls.events=cls.root/"events.json"
        media.call([cls.ff,"-v","error","-f","lavfi","-i","testsrc2=size=640x360:rate=60:duration=9",
                    "-f","lavfi","-i","sine=frequency=680:sample_rate=48000:duration=9",
                    "-c:v","libx264","-preset","ultrafast","-threads","3","-c:a","aac","-shortest",cls.video])
        with wave.open(str(cls.music),"wb") as w:
            w.setnchannels(1);w.setsampwidth(2);w.setframerate(48000)
            w.writeframes((pulses(48000)*32767).astype("<i2").tobytes())
        cls.events.write_text(json.dumps({"complete":True,"length":9,"events":EVENTS}),encoding="utf-8")
        cls.project={"schema":"AC_MONTAGE_PROJECT_V1","recording":str(cls.video),"music":str(cls.music),
                     "events_json":str(cls.events),"player_aliases":["Owner"],"sync":dict(match0=0,video0=0,match1=8,video1=8),
                     "beats":BEATS,"music_duration":10}
    @classmethod
    def tearDownClass(cls):cls.tmp.cleanup()

    def test_production_and_partial_revision_preserve_old_segment_and_audio(self):
        original={p:_sha(p) for p in (self.video,self.music,self.events)}
        out=self.root/"first.mp4"
        result=produce(self.project,out,self.ff,self.fp,instruction="疾走感")
        self.assertEqual(result["status"],"PASS_LOCAL_MEDIA_CANDIDATE")
        self.assertTrue(all(result["qa"]["checks"].values()))
        self.assertEqual(result["qa"]["captured_shots"],0)
        manifest=Path(result["manifest"]);old=_json_read(manifest)
        self.assertEqual(len(old["segments"]),2)
        before=_sha(out);previous=_sha(manifest)
        s=old["plan"]["shots"][1]
        instruction=f"0:{s['output_start']/60+.02:05.2f} のエフェクトを減らす"
        new=revise(manifest,self.root/"second.mp4",None,None,
                   self.ff,self.fp,instruction=instruction,preset="clean")
        self.assertTrue(all(new["qa"]["checks"].values()))
        self.assertEqual(new["qa"]["reused_segments"],1)
        newer=_json_read(new["manifest"])
        self.assertEqual(newer["parent"]["manifest_sha256"],previous)
        self.assertEqual(newer["segments"][0]["file"],old["segments"][0]["file"])
        self.assertTrue(newer["segments"][0]["reused"])
        self.assertFalse(newer["segments"][1]["reused"])
        self.assertEqual(_sha(out),before);self.assertEqual(_sha(manifest),previous)
        self.assertEqual({p:_sha(p) for p in original},original)
        # Both continuous audio tones survive around the exact cut.
        raw=media.call([self.ff,"-v","error","-i",new["output"],"-vn","-ac","1","-ar","48000","-f","f32le","-"]).stdout
        x=np.frombuffer(raw,dtype="<f4");cut=old["plan"]["shots"][0]["output_end"]/60
        for t in (cut-.2,cut+.04):
            samples=x[int(t*48000):int((t+.15)*48000)]
            spec=np.abs(np.fft.rfft(samples*np.hanning(len(samples))))
            hz=np.fft.rfftfreq(len(samples),1/48000)
            for f in (220,680):self.assertGreater(spec[np.abs(hz-f)<12].max(),2.)
        with self.assertRaises(PlanError):produce(self.project,out,self.ff,self.fp)
        self.assertEqual(_sha(out),before)
        # Tampering blocks revision, not silently rebuilding against new inputs.
        segment=manifest.parent/old["segments"][0]["filename"]
        pristine=segment.read_bytes();segment.write_bytes(pristine+b"X")
        with self.assertRaises(PlanError):revise(manifest,self.root/"tamper.mp4",0,.5,self.ff,self.fp)
        self.assertFalse((self.root/"tamper.mp4").exists())
        segment.write_bytes(pristine)

    def test_scan_only_production_without_event_json(self):
        replay=self.root/"scan-only.rofl";replay.write_bytes(b"synthetic")
        p=dict(self.project,replay=str(replay),events_json="")
        opts={"scope":"scan","confirmed_same_replay":True,"confirmed_exclusive":True,"approved":{}}
        def collect(project,options,dest,**kw):
            dest.write_text(json.dumps({"complete":True,"length":9,"events":EVENTS}),encoding="utf-8")
        with patch("montage_studio.production.collect_event_export",side_effect=collect) as scan:
            result=produce(p,self.root/"scan-only.mp4",self.ff,self.fp,capture=opts,preset="clean")
        self.assertEqual(scan.call_count,1)
        self.assertEqual(result["qa"]["captured_shots"],0)
        m=_json_read(result["manifest"])
        self.assertEqual(Path(m["project"]["events_json"]).name,"source-events.json")
        self.assertTrue(all(result["qa"]["checks"].values()))

    def test_real_cutaway_uses_capture_outside_protected_event(self):
        shot=plan()["shots"][0];n=shot["output_end"]-shot["output_start"]
        # Deliberately distinct synthetic picture; no game audio on camera input.
        camera=self.root/"camera.mp4"
        media.call([self.ff,"-v","error","-f","lavfi","-i",f"testsrc=size=640x360:rate=60:duration={n/60}",
                    "-c:v","libx264","-pix_fmt","yuv420p","-threads","3",camera])
        folder=self.root/"cutaway";folder.mkdir()
        settings={"style":"clean","grade":0.,"accent":0.}
        row=render_checked(self.video,shot,folder,"segment-0000.mov",self.ff,self.fp,settings,capture=camera)
        self.assertFalse(row["automatic_repair"])
        self.assertEqual(row["qa"]["frames"],n)
        result=folder/"segment-0000.mov"
        original=folder/"original.mov"
        render_checked(self.video,shot,folder,"original.mov",self.ff,self.fp,settings)
        def frame_at(path,frame):
            return np.frombuffer(media.call([self.ff,"-v","error","-ss",f"{frame/60:.6f}","-i",path,
                    "-frames:v","1","-vf","scale=80:45","-pix_fmt","rgb24","-f","rawvideo","-"]).stdout,dtype=np.uint8).astype(float)
        a=cutaway_ranges(shot)[0][0]+3
        anchor=shot["anchor_output"]-shot["output_start"]
        self.assertGreater(np.mean(np.abs(frame_at(result,a)-frame_at(original,a))),10)
        self.assertLess(np.mean(np.abs(frame_at(result,anchor)-frame_at(original,anchor))),8)

    def test_synthetic_capture_host_full_hybrid_and_restore(self):
        # Fake ReplayAPI and recorder, real renderer and measured raw/WAV.
        # No live LoL API or model is contacted by this test.
        rofl=self.root/"match.rofl";rofl.write_bytes(b"SYNTHETIC_NOT_REAL_ROFL")
        project=dict(self.project,replay=str(rofl))
        opts={"scope":"first","confirmed_same_replay":True,"confirmed_exclusive":True,"approved":{"BLUE":["third"]}}
        class FakeAPI:
            def __init__(self):
                self.pb={"time":1.0,"length":9.0,"paused":False,"speed":2.0,"seeking":False}
                self.state={"selectionName":"Champ1","cameraMode":"fps","cameraAttached":True,
                            "selectionOffset":{"x":0.,"y":0.,"z":0.},"cameraRotation":{"x":0.,"y":50.,"z":0.},"fieldOfView":65.}
                self.closed=False
            def playback(self):return copy.deepcopy(self.pb)
            def render(self):return copy.deepcopy(self.state)
            def set_playback(self,**values):self.pb.update(values)
            def set_render(self,**values):self.state.update(values)
            def seek(self,time):self.pb["time"]=time;return time
            def playerlist(self):return roster
            def close(self):self.closed=True
        roster=[Player(0,"Owner","Owner#X","","Ahri","ORDER",selection_name="Ahri")]+[
            Player(i,f"Other{i}",f"Other{i}#X","",f"Champ{i}","ORDER" if i<5 else "CHAOS",selection_name=f"Champ{i}") for i in range(1,10)]
        api=FakeAPI();old_pb=api.playback();old_render=api.render();log=[]
        class FakeSource:
            def start(self):log.append("source_start")
            def stop(self):log.append("source_stop")
        def scan(api,player,**kw):
            log.append("scan");api.pb["time"]=8.5
            return ScanResult(3,[],9.,True,copy.deepcopy(EVENTS))
        def record(api,src,player,tpl,start,end,kills,raw,stop,progress,audio_factory):
            log.append("record")
            self.assertEqual(api.state["selectionName"],"Ahri");self.assertEqual(api.state["cameraMode"],"top")
            self.assertTrue(api.pb["paused"]);self.assertEqual(api.pb["speed"],1.)
            api.state["cameraMode"]="fps";api.pb["time"]=end
            self.assertEqual(tpl.fps,60);self.assertEqual(tpl.camera_control_mode,"fixed_auto")
            n=round((end-start)*60)
            media.call([self.ff,"-v","error","-f","lavfi","-i",
                        f"testsrc=size=640x360:rate=60:duration={n/60}",
                        "-c:v","libx264","-pix_fmt","yuv420p","-threads","3",raw])
            wav=raw.with_suffix(".wav")
            with wave.open(str(wav),"wb") as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(48000)
                t=np.arange(round((n/60+.1)*48000))/48000
                w.writeframes((.2*np.sin(2*np.pi*680*t)*32767).astype("<i2").tobytes())
            return SimpleNamespace(rig=SimpleNamespace(mode="fps",fell_back=False,third=True),
                duration=n/60,cam_errors=0,qa_event_times=[(k.time-start,k.time-start+.42) for k in kills],
                audio_path=wav,audio_offset=.04)
        backend=Backend(api,FakeSource,scan,lambda x:x,record,lambda p:None)
        from montage_studio import production
        with patch.object(production,"capture_shots",side_effect=lambda *a,**k:capture_shots(*a,**k,backend=backend)):
            out=produce(project,self.root/"hybrid.mp4",self.ff,self.fp,capture=opts,preset="clean")
        self.assertEqual(log,["scan","source_start","record","source_stop"])
        self.assertTrue(api.closed);self.assertEqual(api.playback(),old_pb);self.assertEqual(api.render(),old_render)
        self.assertEqual(out["qa"]["captured_shots"],1)
        m=_json_read(out["manifest"])
        self.assertEqual(m["captures"]["shot-001"]["qa"]["status"],"PASS_CAPTURE_MEASUREMENT_ONLY")
        self.assertFalse(m["formal_montage_acceptance"])
        self.assertTrue(m["segments"][0]["cutaway_ranges"])
        self.assertFalse(m["segments"][1]["cutaway_ranges"])
        self.assertTrue(all(out["qa"]["checks"].values()))
        # Capture data can be reused in style-only revisions; no fresh API call.
        newer=revise(out["manifest"],self.root/"hybrid-style.mp4",0,.6,self.ff,self.fp,preset="cinematic")
        new=_json_read(newer["manifest"])
        self.assertEqual(new["captures"],m["captures"])
        self.assertEqual(newer["qa"]["reused_segments"],1)
        self.assertEqual(log,["scan","source_start","record","source_stop"])
        # A mismatched fresh scan must stop before source startup/capture.
        api2=FakeAPI()
        bad=Backend(api2,FakeSource,lambda *a,**k:ScanResult(2,[],9.,True,EVENTS[:-1]),
                    lambda x:x,record,lambda p:None)
        failroot=self.root/"bad-capture";failroot.mkdir()
        with self.assertRaisesRegex(PlanError,"同一試合"):
            capture_shots(project,m["plan"],opts,failroot,self.ff,self.fp,backend=bad)
        self.assertTrue(api2.closed);self.assertEqual(api2.playback(),old_pb)
        self.assertEqual(list(failroot.iterdir()),[])
        # Camera change must carry new live confirmation.
        with self.assertRaises(PlanError):
            revise(out["manifest"],self.root/"new-camera.mp4",0,.6,self.ff,self.fp,camera_factor=1.2)

    def test_repair_one_time_and_hold_on_persistent_failure(self):
        shot=plan()["shots"][0];root=self.root/"repair";root.mkdir()
        from montage_studio import production_render
        original=production_render.render_segment
        def fail_accent(source,shot,dst,ffmpeg,style,**kw):
            if style["style"]!="clean":raise media.MediaError("synthetic enhanced filter failure")
            return original(source,shot,dst,ffmpeg,style,**kw)
        with patch.object(production_render,"render_segment",side_effect=fail_accent) as mocked:
            r=render_checked(self.video,shot,root,"segment-0000.mov",self.ff,self.fp,
                             {"style":"impact","grade":.4,"accent":.7})
            self.assertTrue(r["automatic_repair"]);self.assertEqual(mocked.call_count,2)
        with patch.object(production_render,"render_segment",side_effect=media.MediaError("broken")) as mocked:
            with self.assertRaises(media.MediaError):render_checked(self.video,shot,root,"broken.mov",self.ff,self.fp,
                                 {"style":"impact","grade":.4,"accent":.7})
            self.assertEqual(mocked.call_count,2);self.assertFalse((root/"broken.mov").exists())


if __name__=="__main__":unittest.main()
