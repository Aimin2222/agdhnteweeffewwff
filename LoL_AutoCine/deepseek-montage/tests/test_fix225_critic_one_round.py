"""fix225: critic one round only (Aimin decision).

The single critic evaluation and its one boosted
re-render stay; a second critic round / re-evaluation
must never fire via config, env, or the revert path.
"""
import inspect
import unittest
from pathlib import Path

from montage_studio import one_click as oc


class CriticOneRoundTests(unittest.TestCase):
    def test_default_is_one(self):
        self.assertEqual(
            oc.DEFAULT_CONFIG["critic_max_rounds"], 1)

    def test_sanitize_clamps_config_to_one(self):
        for value in (2, 5, 99):
            cfg = oc._sanitize_cfg(
                {"critic_max_rounds": value})
            self.assertEqual(cfg["critic_max_rounds"], 1)

    def test_sanitize_keeps_zero_and_one(self):
        for value in (0, 1):
            cfg = oc._sanitize_cfg(
                {"critic_max_rounds": value})
            self.assertEqual(cfg["critic_max_rounds"], value)

    def test_render_cap_unconditional(self):
        src = Path(inspect.getfile(oc)).read_text(
            encoding="utf-8", errors="replace")
        self.assertIn("fix225: critic one round only", src)
        # cap applies after the env override, not only in
        # an else branch, so MONTAGE_CRITIC_ROUNDS=5 with
        # critic_max_rounds=5 cannot raise it above 1.
        env_at = src.index("MONTAGE_CRITIC_ROUNDS")
        cap_at = src.index("max_rounds = min(max_rounds, 1)",
                           env_at)
        self.assertGreater(cap_at, env_at)
        self.assertNotIn("else:\r\n        max_rounds = "
                         "min(max_rounds, 1)", src)

    def test_no_second_critic_evaluation_path(self):
        src = Path(inspect.getfile(oc)).read_text(
            encoding="utf-8", errors="replace")
        # revert re-evaluation gated on max_rounds > 1,
        # which the fix225 cap makes unreachable.
        self.assertIn("and max_rounds > 1", src)
        # exactly one critic_round call site in one_click
        self.assertEqual(
            src.count("video_critic.critic_round("), 1)


if __name__ == "__main__":
    unittest.main()
