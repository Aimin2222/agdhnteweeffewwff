"""fix94: film no seek-pause, critic 400 fallback/1frame, DOR parent folder, UI order."""
import inspect, tempfile, unittest
from pathlib import Path
from unittest import mock
from montage_studio import replay_film, video_critic, killscene

class Fix94Tests(unittest.TestCase):
    def test_film_no_seek_pause_and_clears_selection(self):
        src = inspect.getsource(replay_film.film_shot)
        self.assertNotIn('"paused": True', src)
        self.assertIn('cameraMode', src); self.assertIn('"fps"', src)
        self.assertIn('currentTime', src)
    def test_critic_one_kill_frame_downscaled(self):
        src = inspect.getsource(video_critic.extract_shot_frames)
        self.assertIn('("kill", kill_t)', src)
        self.assertIn('points = [("kill", kill_t)]', src)
        self.assertIn('scale=960', inspect.getsource(video_critic._extract_frame))
    def test_ask_vlm_http400_fallback(self):
        import urllib.error, io, json
        calls=[]
        def fake_post(pl):
            calls.append(pl)
            if "format" in pl:
                raise urllib.error.HTTPError("u",400,"Bad",{},io.BytesIO(b'{"error":"x"}'))
            return {"message":{"content":'{"vividness":3}'}}
        with tempfile.NamedTemporaryFile(suffix=".jpg",delete=False) as f:
            f.write(b"x"); path=f.name
        # monkeypatch urlopen via _post closure is internal; patch urlopen
        orig=video_critic.urllib.request.urlopen
        def fake_urlopen(req,timeout=None):
            pl=json.loads(req.data); calls.append(pl)
            if "format" in pl:
                raise urllib.error.HTTPError("u",400,"Bad",{},io.BytesIO(b'{"error":"x"}'))
            class R:
                def __enter__(s): return s
                def __exit__(s,*a): pass
                def read(s): return b'{"message":{"content":"{\\"vividness\\":3}"}}'
            return R()
        video_critic.urllib.request.urlopen=fake_urlopen
        try:
            out=video_critic._ask_vlm("p",[path],"qwen3-vl:4b","http://x",5,progress=lambda m:None)
        finally:
            video_critic.urllib.request.urlopen=orig
        self.assertEqual(out["vividness"],3); self.assertGreaterEqual(len(calls),3)
        self.assertEqual(calls[0]["keep_alive"],0)
    def test_dor_parent_folder_descends(self):
        with tempfile.TemporaryDirectory() as d:
            sub=Path(d)/"2026-12-10 12_54"; sub.mkdir()
            (sub/"full.mp4").write_bytes(b"x"*10)
            (sub/"TotalEvents.json").write_text("{}")
            video,ctx=killscene.resolve_recording_input(d)
            self.assertTrue(video.endswith("full.mp4"))
    def test_ui_music_before_save(self):
        src=Path(inspect.getfile(video_critic)).with_name("one_click_ui.py").read_text(encoding="utf-8")
        build=src[src.index("def _build"):]
        self.assertLess(build.index("self.music_slot ="), build.index("self.save_slot ="))
if __name__=="__main__": unittest.main()
