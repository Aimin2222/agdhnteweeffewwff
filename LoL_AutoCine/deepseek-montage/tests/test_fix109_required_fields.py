"""fix109: required AI fields gate (old-schema cache rejection)."""
import unittest

from montage_studio import ai_director as ad


def _shot(**kw):
    base = {
        "camera_preset": "orbit_right",
        "target_focus": {"killer": 0.7, "victim": 0.3},
        "target_focus_fallback": "killer_only",
    }
    base.update(kw)
    return base


class RequiredFieldsGateTest(unittest.TestCase):
    def test_complete_result_passes(self):
        self.assertEqual(
            ad.missing_required_ai_fields({"shots": [_shot()]}, 1),
            [])

    def test_old_schema_cache_rejected(self):
        old = {"shots": [{"tier": "hot",
                          "camera_preset": "orbit_right"}]}
        missing = ad.missing_required_ai_fields(old, 1)
        self.assertIn("shot-001:target_focus", missing)
        self.assertIn("shot-001:target_focus_fallback", missing)

    def test_invalid_values_rejected(self):
        bad = {"shots": [_shot(
            target_focus={"killer": 0, "victim": 0},
            target_focus_fallback="whatever",
            camera_preset="no_such_preset")]}
        missing = ad.missing_required_ai_fields(bad, 1)
        self.assertEqual(len(missing), 3)

    def test_short_shots_rejected(self):
        missing = ad.missing_required_ai_fields(
            {"shots": [_shot()]}, 5)
        self.assertTrue(any("shots[" in m for m in missing))

    def test_cache_version_bumped(self):
        self.assertGreaterEqual(ad.CACHE_VERSION, 7)


if __name__ == "__main__":
    unittest.main()
