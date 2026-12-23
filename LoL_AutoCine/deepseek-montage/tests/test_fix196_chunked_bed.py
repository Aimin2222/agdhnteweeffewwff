import math, struct, sys, tempfile, types, unittest, wave
from pathlib import Path
try:
    from montage_studio import one_click as oc
except Exception:
    sys.modules.setdefault("killscene", types.ModuleType("killscene"))
    import importlib.util
    _src = (Path(__file__).resolve().parents[1]
            / "stage196" / "one_click.py")
    _spec = importlib.util.spec_from_file_location(
        "one_click196", _src)
    oc = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(oc)

SEGS_SLOW = [{"start":0.0,"end":3.55,"speed":1.06},
             {"start":3.55,"end":4.45,"speed":0.55},
             {"start":4.45,"end":6.14,"speed":1.0}]
SHOT = {"start":100.0,"anchor_time":104.0,"kill_time":104.0}
ANCHORS=[{"t":1.0,"boundary":0.82,"kind":"onset"},
         {"t":2.5,"boundary":2.31,"kind":"onset"},
         {"t":5.2,"boundary":5.02,"kind":"onset"}]

class ChunkedBed(unittest.TestCase):
    def test_anchors_exact_no_fades(self):
        w,info=oc._game_audio_bed_window(SHOT,6.14,6.14,SEGS_SLOW,anchors=ANCHORS)
        self.assertGreaterEqual(len(w),4)
        for x in w:
            self.assertEqual(x["fade_in"],0.0); self.assertEqual(x["fade_out"],0.0)
            self.assertAlmostEqual(x["anchor_out"],
                oc._ramp_map_source_to_output(SEGS_SLOW,x["anchor_src"]),places=3)
            # anchor lands inside its chunk at 1x offset
            self.assertAlmostEqual(
                x["out_start"]+(x["anchor_src"]-x["src_start"]),
                x["anchor_out"],places=3)
        self.assertEqual(info["drift"]["anchor_max_abs_ms"],0.0)
        self.assertEqual(info["drift"]["kill_ms"],0.0)
    def test_no_overlap_and_duty(self):
        w,info=oc._game_audio_bed_window(SHOT,6.14,6.14,SEGS_SLOW,anchors=ANCHORS)
        for a,b in zip(w,w[1:]):
            self.assertLessEqual(a["out_end"],b["out_start"]+1e-9)
        self.assertGreater(info["drift"]["duty"],0.7)
    def test_single_bed_fallback_without_anchors(self):
        w,info=oc._game_audio_bed_window(SHOT,6.14,6.14,SEGS_SLOW)
        self.assertEqual(len(w),1)
        self.assertIn("bed_start_ms",info["drift"])
    def test_onset_detector(self):
        rate=48000; dur=3.0
        vals=[0]*int(rate*dur)
        for start in (0.5,1.5,2.4):
            for i in range(int(start*rate),int((start+0.25)*rate)):
                vals[i]=int(9000*math.sin(2*math.pi*880*i/rate))
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)/"seg.wav"
            with wave.open(str(p),"wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(rate)
                wf.writeframes(struct.pack("<%dh"%len(vals),*vals))
            on=oc._detect_audio_onsets(str(p))
        ts=[o["t"] for o in on]
        self.assertEqual(len(ts),3)
        for got,exp in zip(ts,(0.5,1.5,2.4)):
            self.assertAlmostEqual(got,exp,delta=0.05)
        for o in on:
            self.assertLess(o["boundary"],o["t"])

if __name__=="__main__":
    unittest.main()
