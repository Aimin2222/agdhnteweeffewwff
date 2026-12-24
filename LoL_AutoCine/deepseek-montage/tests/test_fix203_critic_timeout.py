import inspect, unittest
from montage_studio import video_critic
class TestFix203(unittest.TestCase):
    def test_critic_timeout_floor(self):
        src = inspect.getsource(video_critic.evaluate_shot)
        self.assertIn("max(240", src)
        self.assertIn("fix203", src)
if __name__ == "__main__":
    unittest.main()
