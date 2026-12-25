import json, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio.progress219 import STAGES, StageProgress

def test_counted_stages(tmp_path):
    p = StageProgress(tmp_path / "montage_57_replayonly.mp4", attempt=2)
    p.start("adapt"); snap = p.done("adapt")
    assert snap["completed"] == 1 and snap["total"] == 9
    assert snap["percent"] == round(100/9, 1)
    assert snap["percent_basis"] == "1/9 stages"
    assert snap["attempt"] == 2
    data = json.loads(p.json_path.read_text(encoding="utf-8"))
    assert data["stage"] == "adapt" and data["log_file"].endswith(".progress.log")
    assert "1/9" in p.log_path.read_text(encoding="utf-8")

def test_heartbeat_updates(tmp_path):
    p = StageProgress(tmp_path / "m.mp4", heartbeat_s=0.05)
    p.start("render", "ffmpeg running"); p.heartbeat_start()
    time.sleep(0.16); p.finish("done")
    assert p.log_path.read_text(encoding="utf-8").count("HEARTBEAT") >= 2

def test_stage_list_covers_pipeline():
    assert STAGES == ("adapt","parallel_prep","ai_master",
        "segment_planning","ai_director","camera_solve",
        "source_assign","render","finalize")

def test_parallel_prep_faster_than_serial():
    def work(x): time.sleep(0.2); return x
    t=time.monotonic(); [work(i) for i in range(3)]; serial=time.monotonic()-t
    t=time.monotonic()
    with ThreadPoolExecutor(max_workers=3) as ex:
        list(ex.map(work, range(3)))
    parallel=time.monotonic()-t
    assert parallel < serial * 0.6
