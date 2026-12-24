import inspect, unittest
from montage_studio import video_critic
class TestFix204(unittest.TestCase):
    def test_critic_slim(self):
        src = inspect.getsource(video_critic.evaluate_shot)
        self.assertIn("num_ctx=8192, num_predict=256", src)
        self.assertIn("max_side=224", src)
if __name__ == "__main__":
    unittest.main()
