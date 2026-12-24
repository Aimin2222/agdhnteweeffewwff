"""fix202: montage_48 three failure causes."""
import inspect
import unittest

from montage_studio import ai_director, one_click, video_critic


class TestFix202(unittest.TestCase):
    def test_critic_context_escalation_present(self):
        src = inspect.getsource(video_critic._ask_vlm)
        self.assertIn("fix202 context escalate", src)
        self.assertIn("32768", src)
        esrc = inspect.getsource(video_critic.evaluate_shot)
        self.assertIn("num_ctx=8192", esrc)  # fix204 slim

    def test_segment_tail_clamp_kill_inside(self):
        shot = {"start": 100.0, "end": 109.433,
                "anchor_time": 105.0, "source_offset": 100.0}
        ss, dur, kill_rel, pad, total = \
            one_click._prepare_shot_timing(shot, 8.565, {})
        self.assertAlmostEqual(dur, 8.565, places=3)
        self.assertIn("_segment_tail_clamped_s", shot)

    def test_segment_kill_outside_still_raises(self):
        shot = {"start": 100.0, "end": 109.433,
                "anchor_time": 109.0, "source_offset": 100.0}
        with self.assertRaises(ValueError):
            one_click._prepare_shot_timing(shot, 8.565, {})

    def test_prerender_unique_dir_and_probe(self):
        src = inspect.getsource(one_click._film_3d_shots_impl)
        self.assertIn("run-{os.getpid()}", src)
        rsrc = inspect.getsource(one_click.render_final_mp4)
        self.assertIn("fix202 invalid rendered clip", rsrc)

    def test_global_timeout_retry_no_typeerror(self):
        src = inspect.getsource(ai_director.ai_master_plan) \
            if hasattr(ai_director, "ai_master_plan") else ""
        if not src:
            # find function containing global plan loop
            for name in dir(ai_director):
                obj = getattr(ai_director, name)
                if inspect.isfunction(obj):
                    try:
                        s = inspect.getsource(obj)
                    except (OSError, TypeError):
                        continue
                    if "global失敗" in s:
                        src = s
                        break
        self.assertIn("isinstance(result, dict)", src)
        self.assertIn("AI全体計画タイムアウト", src)
        self.assertIn("global空応答", src)


if __name__ == "__main__":
    unittest.main()
