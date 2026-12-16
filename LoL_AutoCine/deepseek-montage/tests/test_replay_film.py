import unittest
from montage_studio.replay_film import build_recording_request, build_sequence, resolve_rofl
from montage_studio.one_click import assign_render_sources

class ReplayFilmTests(unittest.TestCase):
    def test_recording_request_main_app_schema(self):
        r = build_recording_request(r"E:\lol\out.webm", 10, 15)
        self.assertTrue(r["recording"]); self.assertFalse(r["enforceFrameRate"])
        self.assertNotIn("enable", r); self.assertNotIn("replaySpeed", r)
    def test_sequence_linear_fov40_dist_floor(self):
        shot={"start":100,"end":105,"camera":{"scene_keyframes":[
            {"t":i*0.05,"yaw":i*0.1,"pitch":35,"dist":800} for i in range(101)]}}
        seq=build_sequence(shot,(1000,0,2000))
        self.assertTrue(all(k["blend"]=="linear" for k in seq["cameraPosition"]))
        self.assertTrue(all(k["value"]==40.0 for k in seq["fieldOfView"]))
        self.assertLess(len(seq["cameraPosition"]),101)
    def test_resolve_rofl_folder_empty(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(resolve_rofl(d, lambda m: None))
    def test_assign_preserves_filmed_replayonly(self):
        plan={"shots":[{"shot_id":"s1","filmed_3d":True,"render_source":"c.webm","source_kind":"3d"}],
              "sources":{"recording":None,"replay":"x.rofl"}}
        plan,diag=assign_render_sources(plan,"x.rofl",{"replayonly_mode":True},lambda m:None)
        self.assertEqual(diag["shot_sources"],["3d"]); self.assertFalse(diag["recording_used"])
    def test_assign_preserves_filmed_multiangle(self):
        plan={"shots":[{"shot_id":"s1","filmed_3d":True,"render_source":"c.webm","source_kind":"3d","is_finale":True},
                       {"shot_id":"s2"}],
              "sources":{"recording":"rec.mp4","replay":None}}
        plan,diag=assign_render_sources(plan,"rec.mp4",{},lambda m:None)
        self.assertEqual(plan["shots"][0]["render_source"],"c.webm")
        self.assertEqual(diag["shot_sources"][0],"3d")
if __name__=="__main__": unittest.main()
