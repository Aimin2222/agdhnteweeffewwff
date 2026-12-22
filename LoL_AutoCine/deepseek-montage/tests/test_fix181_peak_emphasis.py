import unittest
from montage_studio import effect_peak as ep
def shot(strength=0.8,dim=True):
    return {"effect_peak":{"status":"ai_selected",
      "candidates":[{"peak_id":0,"time":2.0,"color_rgb":[0.2,0.8,1.0]}],
      "ai":{"peak_id":0,"emphasis":"color_bloom","strength":strength,"dim_before":dim,"window_before":0.15,"window_after":0.35}}}
class T(unittest.TestCase):
    def test_stronger_mapping(self):
        f=";".join(ep.emphasis_filters(shot()))
        self.assertIn("0.440",f)  # 0.55*0.8 sat lift
        self.assertIn("0.224",f)  # 0.28*0.8 dim
    def test_prompt_dim_framing(self):
        p=ep.build_prompt({},{"peak_id":0,"time":1,"kill_offset":0,"color_name":"青","strength":0.5,"glow_area":0.1,"position":[0.5,0.5],"duration":0.2,"audio_rms_ratio":1.0} and [{"peak_id":0,"time":1,"kill_offset":0,"color_name":"青","strength":0.5,"glow_area":0.1,"position":[0.5,0.5],"duration":0.2,"audio_rms_ratio":1.0}])
        self.assertIn("dim_before=true",p)
if __name__ == "__main__": unittest.main()
