import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc
from montage_studio import video_critic as vc

class Mosaic(unittest.TestCase):
    def test_featured_excludes_mosaic(self):
        txt = ad.featured_catalog_text([], progress=lambda *a: None)
        self.assertNotIn("fx_mosaic_character", txt)
    def test_reselect_excludes(self):
        systems, conflicts = vc._technique_catalog()
        cands = vc.build_reselect_candidates([], systems, conflicts)
        ids = [c["id"] for c in cands]
        for x in vc.RESELECT_EXCLUDED_TECHNIQUES:
            self.assertNotIn(x, ids)
        added, removed, err = vc._validate_reselect(
            ["fx_mosaic_character"], [], [], systems, conflicts)
        self.assertIsNone(added)
        self.assertIn("excluded", err)
    def test_background_desat_soft(self):
        shot = {"ai_techniques": ["fx_background_desat"]}
        f = oc._technique127_filters(shot, 2.0)
        self.assertTrue(any("hue=s=0.45" in x for x in f))

class GroupPairs(unittest.TestCase):
    kills = [{"time": 100.0}, {"time": 110.0},
             {"time": 300.0}, {"time": 320.0}]
    def test_candidates(self):
        self.assertEqual(ad.adjacent_group_candidates(self.kills),
                         [[0, 1], [2, 3]])
    def test_partition_always_valid(self):
        r = {"kill_order": [0, 1, 2, 3],
             "group_pairs": [[0, 1], [0, 2], [9, 9], "x"]}
        groups, actions = ad.groups_from_group_pairs(r, self.kills)
        pos = [p for g in groups for p in g["kill_positions"]]
        self.assertEqual(pos, [0, 1, 2, 3])
        self.assertEqual(groups[0]["kill_positions"], [0, 1])
        self.assertTrue(actions)
    def test_none_chosen_singletons(self):
        r = {"kill_order": [3, 2, 1, 0], "group_pairs": []}
        groups, _ = ad.groups_from_group_pairs(r, self.kills)
        self.assertEqual(len(groups), 4)

class HashStrict(unittest.TestCase):
    def test_critic_marker_no_rerender(self):
        a = {"ai_techniques": ["fx_edge_pop"], "x": 1}
        b = dict(a, critic_boosted=True, critic_reason="r",
                  reason="why")
        self.assertEqual(oc._shot_render_hash(a, {}),
                         oc._shot_render_hash(b, {}))
    def test_technique_change_rerenders(self):
        a = {"ai_techniques": ["fx_edge_pop"]}
        b = {"ai_techniques": ["fx_chromatic_burst"]}
        self.assertNotEqual(oc._shot_render_hash(a, {}),
                            oc._shot_render_hash(b, {}))

class FeaturedUsageSort(unittest.TestCase):
    def test_usage_counts_shown(self):
        prev = [{"techniques": ["orbit_left"]}]
        txt = ad.featured_catalog_text(prev, progress=lambda *a: None)
        self.assertIn("使用", txt)

if __name__ == "__main__":
    unittest.main()

class ZoomAlt(unittest.TestCase):
    def test_default_crop(self):
        f = oc._zoom_filter("1.0+0.2*clip(in/120,0,1)",
                            "5*sin(in_time*20)", "0",
                            1920, 1080, 60, {})
        self.assertIn("crop=", f)
        self.assertNotIn("zoompan", f)
        self.assertIn("clip(n/120", f)
    def test_zoompan_coexists(self):
        f = oc._zoom_filter("1.1", "0", "0", 1920, 1080, 60,
                            {"zoom_mode": "zoompan"})
        self.assertIn("zoompan", f)
    def test_probe_cache(self):
        self.assertTrue(hasattr(oc, "_PROBE_CACHE"))
