"""Clock alignment unit + optional real OCR integration. No Windows/LoL claim."""
import math
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from montage_studio import media
from montage_studio.planner import PlanError, Sync
from montage_studio.project import create
from montage_studio.sync_ocr import clock_seconds, infer_sync, _crop, read_clock_sync
from montage_studio.desktop import project_from_fields

def windows(offset=123.37):
    return [[(t,math.floor(t+offset)) for t in [base+j*.167 for j in range(12)]]
            for base in (.1,5.1,9.9)]

class TestClockSync(unittest.TestCase):
    def test_valid_clock(self):
        self.assertEqual(clock_seconds("2:03"),123)
        self.assertEqual(clock_seconds("00:00"),0)
        for v in ("2:60","abc","12.30","-1:02","180:00","23:4"):
            with self.subTest(value=v):self.assertIsNone(clock_seconds(v))

    def test_interval_intersection(self):
        s,r=infer_sync(windows())
        self.assertAlmostEqual(s.to_video(128),4.63,delta=.12)
        self.assertLessEqual(abs(r["offset_seconds"]-123.37),r["uncertainty_seconds"])
        self.assertEqual(r["match_identity"],"NOT_VERIFIED")
        self.assertEqual(r["hud_clock_bias"],"NOT_CALIBRATED")

    def test_discontinuity_hold(self):
        rows=windows();rows[1]=[(t,c+4) for t,c in rows[1]]
        with self.assertRaises(PlanError):infer_sync(rows)

    def test_paused_clock_hold(self):
        rows=windows();rows[1]=[(t,126) for t,c in rows[1]]
        with self.assertRaises(PlanError):infer_sync(rows)

    def test_reading_error_hold(self):
        rows=windows();t,c=rows[1][5];rows[1][5]=(t,c+60)
        with self.assertRaises(PlanError):infer_sync(rows)

    def test_insufficient_hold(self):
        rows=windows();rows[1]=rows[1][:3]
        with self.assertRaises(PlanError):infer_sync(rows)

    def test_crop_validation(self):
        self.assertEqual(_crop([.625,0,.359375,43/180],320,180),(200,0,115,43))
        for roi in ([1,0,.1,.1],[.7,0,.4,.1],[0,0,.01,.01],[0,0,1,1]):
            with self.subTest(roi=roi),self.assertRaises(PlanError):_crop(roi,320,180)

    def test_gui_manual_or_ocr(self):
        base={"recording":"a.mp4","music":"b.wav","events_json":"c.json","aliases":"Owner",
              "match0":"60","video0":"0","match1":"90","video1":"30"}
        self.assertIn("sync",project_from_fields(base))
        o=dict(base,auto_clock=True,same_match=True,clock_roi=".8,0,.1,.1")
        r=project_from_fields(o)
        self.assertNotIn("sync",r);self.assertTrue(r["clock_ocr"]["continuous_same_match"])
        with self.assertRaises(ValueError):project_from_fields(dict(o,same_match=False))

    def test_unconfirmed_recording_hold_before_ocr(self):
        with self.assertRaises(PlanError):read_clock_sync(None,None,{},None)

FONT=Path(os.environ.get("AC_MONTAGE_TEST_FONT","/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"))
@unittest.skipUnless(shutil.which("tesseract") and shutil.which("ffmpeg") and shutil.which("ffprobe") and FONT.is_file(),
                     "optional real OCR requires installed Tesseract, FFmpeg and explicit test font")
class TestRealClockOCR(unittest.TestCase):
    def test_synthetic_video_real_ocr(self):
        try:
            from PIL import Image,ImageDraw,ImageFont
        except ImportError:self.skipTest("Pillow missing (test fixture only)")
        with tempfile.TemporaryDirectory(prefix="ac-clock-") as td:
            p=Path(td)/"clock.mp4"
            font=ImageFont.truetype(str(FONT),26)
            ff,fp=media.tools()
            args=[ff,"-v","error","-f","rawvideo","-pixel_format","rgb24","-video_size","320x180",
                  "-framerate","60","-i","-","-f","lavfi","-i","sine=frequency=680:sample_rate=48000:duration=12","-shortest","-c:a","aac","-c:v","libx264","-pix_fmt","yuv420p","-preset","ultrafast",
                  "-threads","2",str(p)]
            proc=subprocess.Popen(args,stdin=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                for i in range(720):
                    sec=math.floor(i/60+123.37)
                    im=Image.new("RGB",(320,180),(30,30,30))
                    ImageDraw.Draw(im).text((206,4),f"{sec//60}:{sec%60:02d}",fill="white",font=font)
                    proc.stdin.write(im.tobytes())
                proc.stdin.close()
                self.assertEqual(proc.wait(timeout=30),0)
            finally:
                if proc.poll() is None:proc.kill();proc.wait()
                if not proc.stdin.closed:proc.stdin.close()
                proc.stderr.close()
            music=Path(td)/"song.wav";events=Path(td)/"events.json";out=Path(td)/"montage.mp4"
            media.call([ff,"-v","error","-f","lavfi","-i","sine=frequency=220:sample_rate=48000:duration=10",music])
            events.write_text(json.dumps({"complete":True,"events":[
                {"event_id":1,"time":128.,"killer":"Owner","victim":"Enemy1","assisters":[]},
                {"event_id":2,"time":132.,"killer":"Owner","victim":"Enemy2","assisters":[]}]}),encoding="utf-8")
            result=create({"schema":"AC_MONTAGE_PROJECT_V1","recording":str(p),"music":str(music),
                "events_json":str(events),"player_aliases":["Owner"],"beats":[i*.5 for i in range(20)],
                "clock_ocr":{"roi":[.625,0,.359375,43/180],"continuous_same_match":True}},out,ff,fp)
            r=result["plan"]["sync_analysis"];s=Sync(**r["sync"])
            self.assertTrue(all(result["qa"]["checks"].values()))
            self.assertEqual(len(result["plan"]["shots"]),2)
            self.assertTrue(out.is_file())
            self.assertFalse(result["formal_montage_acceptance"])
            self.assertAlmostEqual(r["offset_seconds"],123.37,delta=.10)
            self.assertLessEqual(r["uncertainty_seconds"],.16)
            self.assertGreaterEqual(r["accepted_samples"],27)
            self.assertAlmostEqual(s.to_video(130),6.63,delta=.10)

if __name__=="__main__":unittest.main()
