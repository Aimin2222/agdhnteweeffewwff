"""fix228: catalog split by family (Aimin).

No compression, no batching, per-shot judgment unchanged.
Scene-relevant families first in detail, other families
ID-only, every id stays selectable.
"""
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad


def _sections(text):
    """[(system, heading_kind, body)] for catalog lines."""
    out = []
    for line in text.splitlines():
        if line.startswith("[") and "]" in line:
            sys_name = line[1:line.index("]")]
            if (sys_name in ad._CATALOG_SYSTEM_ORDER
                    and "・" in line.split(":", 1)[0]):
                kind = ("detail" if "・詳細:" in line else
                        "relevant" if "・関係あり:" in line
                        else "id_only")
                out.append((sys_name, kind, line))
    return out


class DetailSystems(unittest.TestCase):
    def test_section_base(self):
        self.assertEqual(
            ad.catalog_detail_systems("climax"),
            ("spatial", "temporal", "color",
             "skill_emphasis"))

    def test_skillshot_material_adds_skill_families(self):
        systems = ad.catalog_detail_systems(
            "mid", skillshot=True)
        self.assertIn("skill_emphasis", systems)
        self.assertIn("character_follow", systems)

    def test_multi_kill_material_adds_spatial_camera(self):
        systems = ad.catalog_detail_systems(
            "quiet", multi_kill=3)
        self.assertIn("spatial", systems)
        self.assertIn("camera", systems)

    def test_unknown_section_falls_back_to_mid(self):
        self.assertEqual(
            ad.catalog_detail_systems("nope"),
            ad.catalog_detail_systems("mid"))

    def test_featured_alias_single_source(self):
        self.assertIs(ad._FEATURED_BY_SECTION,
                      ad._CATALOG_DETAIL_BY_SECTION)


class ShotCatalogSplit(unittest.TestCase):
    def test_all_selectable_ids_present_every_section(self):
        selectable = [t for t in ad.VALID_TECHNIQUES
                      if t not in
                      ad.PRESENTATION_EXCLUDED_TECHNIQUES]
        self.assertEqual(len(selectable), 166)
        for sec in ad._CATALOG_DETAIL_BY_SECTION:
            text = ad.featured_catalog_text(
                [], set(), sec, 0, 0.5,
                progress=lambda *a: None)
            for tid in selectable:
                self.assertIn(tid, text, (sec, tid))
            for tid in ad.PRESENTATION_EXCLUDED_TECHNIQUES:
                # excluded ids never presented as selectable;
                # conflict line must not resurrect them either
                self.assertNotIn(tid, text, (sec, tid))

    def test_relevant_families_first_id_only_after(self):
        text = ad.featured_catalog_text(
            [], set(), "climax", 0, 0.9,
            progress=lambda *a: None)
        sections = _sections(text)
        self.assertEqual(
            [s for s, _, _ in sections[:4]],
            ["spatial", "temporal", "color",
             "skill_emphasis"])
        kinds = [k for _, k, _ in sections]
        self.assertEqual(kinds[:4], ["relevant"] * 4)
        self.assertTrue(
            all(k == "id_only" for k in kinds[4:]))
        self.assertEqual(len(sections), 11)

    def test_featured_marked_35_inside_families(self):
        text = ad.featured_catalog_text(
            [], set(), "mid", 0, 0.5,
            progress=lambda *a: None)
        self.assertEqual(text.count("*"), 36)  # header + 35
        self.assertNotIn("[featured]", text)

    def test_skillshot_multi_move_families_up(self):
        text = ad.featured_catalog_text(
            [], set(), "quiet", 0, 0.3,
            progress=lambda *a: None,
            skillshot=True, multi_kill=2)
        sections = _sections(text)
        relevant = [s for s, k, _ in sections
                    if k == "relevant"]
        for sys_name in ("character_follow",
                         "skill_emphasis", "spatial"):
            self.assertIn(sys_name, relevant)

    def test_banned_ids_absent(self):
        banned = ad.neg_banned_techniques(
            ["neg_no_shake", "neg_no_flash"])
        text = ad.featured_catalog_text(
            [], banned, "climax", 0, 0.9,
            progress=lambda *a: None)
        for tid in banned:
            self.assertNotIn(tid, text)


class CompactCatalogSplit(unittest.TestCase):
    def test_global_all_families_detailed(self):
        sections = _sections(ad.TECHNIQUE_CATALOG_COMPACT)
        self.assertEqual(len(sections), 11)
        self.assertTrue(
            all(k == "detail" for _, k, _ in sections))
        # descriptions present in detail sections
        self.assertIn("orbit_left(左回り込み",
                      ad.TECHNIQUE_CATALOG_COMPACT)

    def test_scene_detail_vs_id_only(self):
        text = ad._compact_technique_catalog(
            section_key="climax")
        sections = _sections(text)
        self.assertEqual(
            [s for s, _, _ in sections[:4]],
            ["spatial", "temporal", "color",
             "skill_emphasis"])
        by_sys = {s: (k, body) for s, k, body in sections}
        # detail family carries descriptions
        self.assertIn("shake(キル衝撃", by_sys["spatial"][1])
        # ID-only family: ids present, no descriptions
        kind, body = by_sys["lens"]
        self.assertEqual(kind, "id_only")
        self.assertIn("fx_rgb_split", body)
        self.assertNotIn("(", body.split(":", 1)[1])

    def test_scene_catalog_keeps_every_selectable_id(self):
        for sec in ad._CATALOG_DETAIL_BY_SECTION:
            text = ad._compact_technique_catalog(
                section_key=sec)
            for tid in ad.VALID_TECHNIQUES:
                if tid in ad.PRESENTATION_EXCLUDED_TECHNIQUES:
                    continue
                self.assertIn(tid, text, (sec, tid))

    def test_scene_catalog_smaller_than_all_detail(self):
        for sec in ad._CATALOG_DETAIL_BY_SECTION:
            scene = ad._compact_technique_catalog(
                section_key=sec)
            self.assertLess(
                ad.estimate_tokens(scene),
                ad.estimate_tokens(
                    ad.TECHNIQUE_CATALOG_COMPACT), sec)

    def test_no_excluded_example_in_scene_guide(self):
        self.assertNotIn("aud_fade_out_finale",
                         ad.TECHNIQUE_CATALOG_COMPACT)


class ShotPromptWiring(unittest.TestCase):
    def test_shot_prompt_carries_split_catalog(self):
        kills = [{"time": 100.0, "skillshot": True,
                  "multi_kill_count": 2,
                  "killer": "A", "victim": "B"}]
        gp = {"kill_order": [0], "mood": "cinematic",
              "edit_plan": [{
                  "shot_duration_seconds": 5.0,
                  "pre_kill_seconds": 3.0,
                  "cut_on": "beat",
                  "kill_on": "downbeat",
                  "transition_in": "cut",
                  "transition_seconds": 0.0,
                  "source": "replay",
                  "group_kill_positions": [0],
                  "group_emphasis_positions": [0],
                  "dominant_color": "cyan"}],
              "neg_profile": [],
              "finale_style": "pull_back_fade",
              "music_start": 0.0, "music_duration": 30}
        analysis = {"duration": 60, "bpm": 140,
                    "beats": [i * 0.4 for i in range(150)],
                    "downbeats": [i * 1.6
                                  for i in range(40)],
                    "energy_curve": [0.9] * 60}
        prompt = ad.build_shot_prompt(
            gp, kills, 0, [], analysis=analysis,
            progress=lambda *a: None)
        self.assertIn("技術カタログ系統別", prompt)
        self.assertIn("・関係あり:", prompt)
        self.assertIn("・IDのみ:", prompt)
        # skillshot+multi material: skill families relevant
        self.assertIn("[skill_emphasis]スキル強調・関係あり:",
                      prompt)


if __name__ == "__main__":
    unittest.main()
