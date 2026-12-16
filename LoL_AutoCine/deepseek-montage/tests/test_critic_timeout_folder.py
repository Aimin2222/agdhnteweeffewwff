"""fix91: critic timeout aborts+completes; recording folder selection."""
import sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import video_critic, one_click

class CriticTimeout(unittest.TestCase):
    def test_timeout_aborts_round_no_retry(self):
        plan={"shots":[{"shot_id":"shot-001"},{"shot_id":"shot-002"}]}
        logs=[]
        with mock.patch.object(video_critic,"extract_shot_frames",return_value=[("kill","x.jpg")]), \
             mock.patch.object(video_critic,"_ask_vlm",side_effect=TimeoutError("timed out")) as ask:
            out,changed=video_critic.critic_round(plan,"v.mp4",{"critic_abort_on_timeout":True},Path("/tmp"),progress=logs.append)
        self.assertEqual(changed,0); self.assertEqual(ask.call_count,1)
        self.assertEqual(out["critic"]["error"],"timeout")
        self.assertTrue(any("[CRITIC] TIMEOUT at shot-001" in x for x in logs))
        self.assertFalse(one_click._critic_is_unrated(out["critic"]))
    def test_think_false_payload(self):
        self.assertIs(video_critic._vlm_payload("p",[],"qwen3-vl:4b")["think"],False)
    def test_recording_dir_config(self):
        self.assertTrue(one_click.DEFAULT_CONFIG["critic_abort_on_timeout"])
        import inspect
        self.assertIn("recording_dir",inspect.signature(one_click.one_click_pipeline).parameters)
    def test_ui_folder_slot_source(self):
        src=(Path(__file__).resolve().parents[1]/"montage_studio"/"one_click_ui.py").read_text(encoding="utf-8")
        self.assertIn("class RecordingDirSlot",src)
        self.assertIn("getExistingDirectory",src)
        self.assertIn("self.recording_slot = RecordingDirSlot()",src)
if __name__=="__main__": unittest.main()
