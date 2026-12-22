import unittest
from montage_studio import effect_peak as ep
from montage_studio.one_click import _effect_peak_beat_info
class T(unittest.TestCase):
    def test_beat_info(self):
        bi=_effect_peak_beat_info({"output_start":10.0},{"beats":[10,11,12],"downbeats":[10,12]},1.0,pad_before=0.5)
        self.assertEqual(bi["peak_base_output_s"],10.5)
        self.assertEqual(bi["downbeats"],[10,12])
    def test_prompt_offset(self):
        c=[{"peak_id":0,"time":1,"kill_offset":0,"color_name":"青","strength":0.5,"glow_area":0.1,"position":[0.5,0.5],"duration":0.2,"audio_rms_ratio":1.0,"beat_offset_ms":-403.0}]
        self.assertIn("-403.0ms",ep.build_prompt({},c))
if __name__ == "__main__": unittest.main()
