import unittest
from montage_studio import janetto_refs, one_click, video_critic

class Fix102(unittest.TestCase):
    def test_ca_forced_zero(self):
        cfg = one_click._sanitize_cfg({"kill_ca_shift": 8})
        self.assertEqual(cfg["kill_ca_shift"], 0)
    def test_frames_per_category_expanded(self):
        self.assertGreaterEqual(janetto_refs.FRAMES_PER_CATEGORY, 24)
    def test_missing_scores_unrated(self):
        ev = video_critic._normalise_evaluation({"reason": "x"})
        self.assertTrue(ev["unrated"]); self.assertIsNone(ev["score_average"])
    def test_present_scores_rated(self):
        ev = video_critic._normalise_evaluation(
            {"vividness":4,"color_harmony":4,"motion_energy":3})
        self.assertFalse(ev.get("unrated", False))
    def test_rotation(self):
        import json, tempfile, pathlib
        orig_lib = janetto_refs.LIB_DIR
        with tempfile.TemporaryDirectory() as td:
            lib = pathlib.Path(td); rows=[]
            for i in range(6):
                f=lib/f"f{i}.jpg"; f.write_bytes(b"x"); rows.append({"path":str(f)})
            (lib/"manifest.json").write_text(json.dumps({"categories":{"normal":rows}}))
            janetto_refs.LIB_DIR = lib
            try:
                a=janetto_refs.load_reference_paths("normal",3,offset=0)
                b=janetto_refs.load_reference_paths("normal",3,offset=3)
                self.assertNotEqual(a,b)
            finally:
                janetto_refs.LIB_DIR = orig_lib
if __name__=="__main__": unittest.main()

class Fix102CriticPrompt(unittest.TestCase):
    def test_compact_prompt_with_refs(self):
        from montage_studio.janetto_style import build_critic_prompt
        p = build_critic_prompt({"shot_id":"shot-001"}, ["strip"], n_refs=3, compact=True)
        self.assertIn("reference", p.lower())
        self.assertLess(len(p), 1500)
