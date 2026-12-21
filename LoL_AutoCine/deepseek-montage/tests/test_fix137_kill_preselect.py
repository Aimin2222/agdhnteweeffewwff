import sys, unittest
from pathlib import Path; sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad

class T(unittest.TestCase):
    def kills(self,n): return [{"time":i*30.0,"killer":"A","victim":"B","multi_kill_count":1} for i in range(n)]
    def test_parse(self):
        self.assertEqual(ad._parse_preselect({"selected_kills":[3,3,99,-1,5,"x",True]},60),[3,5])
        self.assertEqual(len(ad._parse_preselect({"selected_kills":list(range(30))},60)),12)
        self.assertEqual(ad._parse_preselect({},60),[])
    def test_prompt_small(self):
        p=ad.build_preselect_prompt({"duration":90,"bpm":200},self.kills(60),{})
        self.assertLess(len(p),6000)
        self.assertIn("60件",p)
    def test_ask_retry_then_ok(self):
        calls=[]
        def fake(*a,**k):
            calls.append(1)
            return {"selected_kills":[1,2]} if len(calls)==1 else {"selected_kills":[0,5,9,14,20,30,40,50]}
        orig=ad._ask_ollama; ad._ask_ollama=fake
        try:
            sel=ad.ask_kill_preselect({"duration":90,"bpm":200},self.kills(60),{},progress=lambda *a:None)
        finally: ad._ask_ollama=orig
        self.assertEqual(sel,[0,5,9,14,20,30,40,50]); self.assertEqual(len(calls),2)
    def test_threshold(self):
        self.assertEqual(ad.PRESELECT_THRESHOLD,15)
if __name__=="__main__": unittest.main()
