import unittest
from montage_studio import ai_director as ad
from montage_studio.camera_presets import generate_sequence_keys

def _shot(**kw):
    s={"tier":"hot","lut":"sun","camera_preset":"orbit_right",
       "camera_distance_mult":1.2,"camera_yaw_offset_deg":0,
       "camera_pitch_deg":44,"camera_track_target":"midpoint",
       "target_focus":{"killer":0.6,"victim":0.4},
       "target_focus_fallback":"killer_only","punch_strength":0.1,
       "transition_in":"fade","speed_ramp_slow":0.6,
       "speed_ramp_fast":1.08,"skillshot_color":"gold",
       "skillshot_emphasis":0.7,"saturation":1.08,"contrast":1.08,
       "bloom_opacity":0.16,"shake":0.8,"flash_brightness":0.15,
       "cinema_bar_fraction":0.06,
       "viewpoint_sequence":["wide_establish","push_in"],
       "kill_effect":"flash","beat_effect":"both","camera_mode":"preset","motion_blur":"low"}
    s.update(kw); return s

class Fix111(unittest.TestCase):
    def test_gate_accepts_new_fields(self):
        shots=[_shot(skillshot_color=c,kill_effect=e,
                     camera_preset=p) for c,e,p in
               [("gold","flash","orbit_right"),
                ("cyan","ca_pulse","push_in"),
                ("red","none","high_crane"),
                ("violet","zoom_punch","orbit_left")]]
        self.assertEqual(ad.missing_required_ai_fields({"shots":shots},4),[])
    def test_gate_rejects_missing_and_same(self):
        shots=[_shot() for _ in range(4)]
        m=ad.missing_required_ai_fields({"shots":shots},4)
        self.assertNotIn("skillshot_color_all_same",m)
        shots[0].pop("viewpoint_sequence")
        m=ad.missing_required_ai_fields({"shots":shots},4)
        self.assertTrue(any("viewpoint_sequence" in x for x in m))
    def test_sequence_keys_smooth(self):
        keys=generate_sequence_keys(["wide_establish","push_in","high_crane"],
            kill_rel=4.0,total_dur=5.0,fps=60,dist_mult=1.2)
        self.assertEqual(len(keys),300)
        jumps=[abs(keys[i+1]["yaw"]-keys[i]["yaw"]) for i in range(len(keys)-1)]
        self.assertLess(max(jumps),1.0)
    def test_sequence_keys_invalid(self):
        with self.assertRaises(ValueError):
            generate_sequence_keys([],4.0,5.0,60,dist_mult=1.2)
    def test_zoompan_supersampled(self):
        import inspect
        from montage_studio import one_click as oc
        src=inspect.getsource(oc._render_shot_base)
        self.assertIn("scale={2*w}:{2*h}",src)
        self.assertIn("ai_kill_effect",src)
    def test_speed_ramp_interpolates_slow(self):
        import inspect
        from montage_studio import one_click as oc
        src=inspect.getsource(oc._apply_speed_ramp_per_segment)
        self.assertIn("minterpolate",src)
if __name__=="__main__":
    unittest.main()

class BeatSync(unittest.TestCase):
    def test_measure(self):
        from montage_studio.one_click import measure_beat_sync
        shots=[{"output_start":1.2,"ai_edit":{"pre_kill_seconds":4.0}}]
        r=measure_beat_sync(shots,[0,0.6,1.2,5.2],[1.2,5.2])
        self.assertEqual(r["cut_beat_delta_ms"],[0])
        self.assertEqual(r["kill_downbeat_delta_ms"],[0])

class FreeKeys(unittest.TestCase):
    def test_free(self):
        from montage_studio.camera_presets import generate_free_keys
        keys=generate_free_keys([
            {"beat_offset":0,"yaw":0,"pitch":48,"dist":2100,"easing":"smoothstep"},
            {"beat_offset":8,"yaw":20,"pitch":42,"dist":1400,"easing":"smoothstep"}],
            total_dur=5.0,fps=60,beat_period=0.3)
        self.assertEqual(len(keys),300)
        self.assertGreater(keys[-1]["yaw"],15)

class Boundary(unittest.TestCase):
    def test_free_invalid(self):
        from montage_studio.camera_presets import generate_free_keys
        for bad in ([],[{"beat_offset":0,"yaw":0,"pitch":48,"dist":2000,"easing":"linear"}],
                    [{"beat_offset":0,"yaw":0,"pitch":48,"dist":2000,"easing":"bad"},
                     {"beat_offset":4,"yaw":0,"pitch":48,"dist":2000,"easing":"linear"}]):
            with self.assertRaises(ValueError):
                generate_free_keys(bad,5.0,60,beat_period=0.3)
    def test_gate_free_missing_keyframes(self):
        s=_shot(camera_mode="free")
        m=ad.missing_required_ai_fields({"shots":[s]},1)
        self.assertTrue(any("camera_keyframes" in x for x in m))

class SegmentKeys(unittest.TestCase):
    def test_segments(self):
        from montage_studio.camera_presets import generate_segment_keys
        keys=generate_segment_keys([
            {"beat_start":0,"beat_end":8,"preset":"wide_establish","easing":"smoothstep"},
            {"beat_start":8,"beat_end":16,"preset":"low_hero","easing":"smoothstep"}],
            kill_rel=4.0,total_dur=5.0,fps=60,dist_mult=1.2,beat_period=0.3)
        self.assertEqual(len(keys),300)
    def test_gate_segments_overlap(self):
        s=_shot(camera_mode="preset_sequence",camera_segments=[
            {"beat_start":0,"beat_end":8,"preset":"wide_establish","easing":"smoothstep"},
            {"beat_start":4,"beat_end":12,"preset":"push_in","easing":"smoothstep"}])
        m=ad.missing_required_ai_fields({"shots":[s]},1)
        self.assertTrue(any("camera_segments" in x for x in m))
