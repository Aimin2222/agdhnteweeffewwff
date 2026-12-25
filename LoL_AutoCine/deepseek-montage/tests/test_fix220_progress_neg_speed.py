import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio.progress219 import StageProgress, infer_waiting


def test_progress_waiting_sub_and_events(tmp_path):
    p = StageProgress(tmp_path / "m57.mp4", attempt=3)
    p.start("ai_master")
    snap = p.message("  [AI-MASTER] shot-003/9 attempt=1 "
                     "problems=['neg_conflict']")
    assert "AI" in snap["waiting_for"]
    assert "shot-003" in snap["waiting_for"]
    assert snap["sub_progress"] == {
        "current": 3, "total": 9, "label": "3/9"}
    assert snap["stage_elapsed_s"] >= 0
    assert snap["last_log_at"]
    assert snap["events"][-1]["attempt"] == 1
    snap = p.message("  [RENDER-RETRY] shot 1 attempt 1 failed")
    assert "ffmpeg" in snap["waiting_for"] or \
        "render" in snap["waiting_for"]
    assert any(e["kind"] == "retry" for e in snap["events"])
    log = p.log_path.read_text(encoding="utf-8")
    assert "waiting=" in log and "sub=3/9" in log
    data = json.loads(p.json_path.read_text(encoding="utf-8"))
    assert data["attempt"] == 3 and data["events"]


def test_progress_stall_warning_not_kill(tmp_path):
    p = StageProgress(tmp_path / "m.mp4", heartbeat_s=0.05,
                      stall_after_s=0.12)
    p.start("render", "ffmpeg running")
    p.heartbeat_start()
    time.sleep(0.35)
    snap = p.finish("done")
    assert any(e["kind"] == "stall" for e in snap["events"])
    assert "STALL-WARN" in p.log_path.read_text(
        encoding="utf-8")


def test_infer_waiting_kinds():
    assert "撮影" in infer_waiting("[FILM] shot-005")[0]
    assert "critic" in infer_waiting("[CRITIC] shot-001")[0]
    assert infer_waiting("hello")[0] is None


def _row218(**kw):
    row = {"transition_mask": "dark_mask", "zoom_type": "approach_push",
           "zoom_endpoint_timing": "approach_end",
           "merihari_profile": "static_push_hold",
           "distance_band": "mid", "pitch_band": "mid",
           "height_transition": "none",
           "viewpoint_sequence": ["wide_establish"],
           "techniques": [], "kill_effect": "none",
           "skillshot_color": "cyan", "camera_preset": "orbit_left",
           "speed_ramp_slow": 0.8}
    row.update(kw)
    return row


def test_diversity_deadline_warn_accept_type():
    probs = ad.diversity_deadline_problems(
        [_row218()] * 8, _row218(), 8, 9)
    assert probs
    structural, deadline = ad.split_deadline_problems(probs)
    assert structural == [] and deadline == probs
    # assembled monotony is named but is deadline-type only
    div = [p for p in ad.diversity_problems([_row218()] * 9)
           if "diversity_deadline" in p]
    assert div
    assert all(ad.is_deadline_problem(p) for p in div)


def test_neg_exclusion_prompt_and_correction():
    text = ad.neg_exclusion_text(
        ["neg_no_flash", "neg_no_extra_fx"],
        ["shot-001:neg_conflict:neg_no_flash+bloom_opacity"])
    assert "neg_no_flash+bloom_opacity" in text
    assert "どちらか一方を外す" in text
    assert "flash/bloom" in text
    assert "fx_*" in text and "最大1個" in text
    assert ad.neg_exclusion_text([]) == ""


def test_shot_prompt_budget_and_neg_line():
    kills = [{"time": 100 + i * 60, "skillshot": True,
              "multi_kill_count": 1, "killer": "LeeSin",
              "victim": "X"} for i in range(9)]
    gp = {"kill_order": list(range(9)), "edit_plan": [{}] * 9,
          "mood": "hot",
          "neg_profile": ["neg_no_shake", "neg_no_flash",
                          "neg_no_extra_fx"],
          "dominant_color_plan": ["violet"] * 9,
          "finale_style": "x"}
    p0 = ad.build_shot_prompt(gp, kills, 0, [],
                              progress=lambda *a: None)
    stats = ad.prompt_stats(p0)
    assert stats["est_tokens"] <= 5000, stats
    assert "neg_no_flash宣言中" in p0
    assert "flash/bloom" in p0
    # montage_56 shot prompts were 6,823-8,190 est tokens
    assert stats["chars"] < 14000
