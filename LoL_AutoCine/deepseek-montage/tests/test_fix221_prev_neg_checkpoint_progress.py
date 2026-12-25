"""fix221: review priorities 1-4.

1 prev_choices carries fix218 + per-shot neg (deadline
  false-fire root cause, montage_56).
2 per-shot neg / template consistency, always-pass
  template examples.
3 per-shot AI checkpoint resume (abort != discard all).
4 progress failure record + budgets + same-error circuit.
"""
import copy
import json
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio.progress219 import StageProgress


def _row(**kw):
    r = {
        "tier": "medium", "lut": "warm",
        "camera_preset": "push_in",
        "camera_distance_mult": 1.1,
        "camera_yaw_offset_deg": 0, "camera_base_yaw_deg": 0,
        "camera_pitch_deg": 42,
        "camera_track_target": "protagonist",
        "target_focus": {"killer": 0.7, "victim": 0.3},
        "target_focus_fallback": ["killer_only", "victim_only"],
        "punch_strength": 0.1, "transition_in": "cut",
        "speed_ramp_fast": 1.08, "speed_ramp_slow": 0.6,
        "skillshot_color": "gold", "skillshot_emphasis": 0.7,
        "effect_enhance_strength": 0.7,
        "effect_enhance_window_before": 0.15,
        "effect_enhance_window_after": 0.35,
        "skillshot_timing": "kill", "saturation": 1.08,
        "contrast": 1.08, "bloom_opacity": 0.16,
        "shake": 0.0, "shake_intensity": "weak",
        "flash_brightness": 0.0, "cinema_bar_fraction": 0.06,
        "viewpoint_sequence": ["wide_establish", "push_in"],
        "kill_effect": "zoom_punch", "beat_effect": "none",
        "camera_mode": "preset",
        "camera_keyframes": [
            {"beat_offset": 0, "yaw": 0, "pitch": 52,
             "dist": 2100, "easing": "smoothstep"},
            {"beat_offset": 8, "yaw": 20, "pitch": 30,
             "dist": 1500, "easing": "ease_in_out"}],
        "motion_blur": "low", "distance_band": "mid",
        "pitch_band": "mid", "height_transition": "rising",
        "capture_passes": [{"preset": "push_in",
                            "distance_band": "close",
                            "pitch_band": "low"}],
        "techniques": ["push_in_cam", "fx_skill_color_wash"],
        "neg": [],
        "camera_kill_moment": {
            "primary_technique": "cam_push_in_fast",
            "secondary_technique": None,
            "intensity": "medium", "timing": "at"},
        "subject_occupancy_target_pct": 10,
        "emphasis_primary": "push_in",
        "dominant_color": "gold",
        "transition_mask": "dark_mask",
        "transition_mask_seconds": 0.25,
        "transition_mask_strength": 0.6,
        "zoom_type": "approach_push",
        "zoom_endpoint_timing": "kill",
        "zoom_endpoint_offset_s": 0.0, "zoom_peak_pct": 14,
        "merihari_profile": "static_push_hold",
        "merihari_hold_before_s": 0.5,
        "merihari_push_seconds": 0.5,
        "merihari_hold_after_s": 0.4,
        "merihari_pull_seconds": 0.8,
        "merihari_strength": 0.7,
        "push_in_rate_pct_per_s": 25,
        "push_in_duration_s": 1.8,
        "push_in_curve": "accelerate",
        "pull_back_after_push": True, "reason": "test",
    }
    r.update(kw)
    return r


def test_prev_row_carries_fix218_and_neg():
    prev = ad._prev_choice_row(_row(neg=["neg_no_flash"]))
    for f in ("transition_mask", "zoom_type",
              "zoom_endpoint_timing", "merihari_profile",
              "neg"):
        assert prev[f], f
    assert prev["neg"] == ["neg_no_flash"]


def test_deadline_no_false_fire_with_varied_prev():
    # montage_56 shape: prev built by the real builder,
    # fix218 values already varied -> no deadline problem
    prev = [ad._prev_choice_row(_row()),
            ad._prev_choice_row(_row(
                transition_mask="blur_mask",
                zoom_type="snap_cut",
                zoom_endpoint_timing="beat",
                merihari_profile="push_hold_pull",
                camera_preset="orbit_left",
                viewpoint_sequence=["orbit_left"],
                kill_effect="ca_pulse",
                skillshot_color="violet"))]
    cand = _row(camera_preset="high_crane",
                viewpoint_sequence=["high_crane"],
                kill_effect="edge_pop",
                skillshot_color="cyan")
    probs = ad.diversity_deadline_problems(prev, cand, 8, 9)
    assert not [p for p in probs if "diversity_deadline" in p], probs
    # monotony still named, and correction shows used values
    mono = [ad._prev_choice_row(_row()) for _ in range(3)]
    probs = ad.diversity_deadline_problems(mono, _row(), 8, 9)
    assert any("zoom_type_diversity_deadline" in p
               for p in probs)
    text = ad._diversity_correction_text(probs, mono, [])
    assert "approach_push" in text
    assert "現在[]のみ" not in text


def test_neg_usage_counts_own_neg_only():
    prev = [ad._prev_choice_row(_row(neg=["neg_no_flash"])),
            ad._prev_choice_row(_row())]
    text = ad.neg_usage_text(prev, ["neg_no_shake"])
    assert "flash=1" in text, text
    assert "shake=0" in text, text


def _prompt(neg_profile):
    kills = [{"time": 100 + i * 60, "skillshot": True,
              "multi_kill_count": 1, "killer": "LeeSin",
              "victim": "X"} for i in range(9)]
    gp = {"kill_order": list(range(9)), "edit_plan": [{}] * 9,
          "mood": "hot", "neg_profile": neg_profile,
          "dominant_color_plan": ["violet"] * 9,
          "finale_style": "x"}
    return ad.build_shot_prompt(gp, kills, 0, [],
                                progress=lambda *a: None)


def test_template_neg_consistency():
    # neg_no_extra_fx alone must not zero bloom/flash
    p = _prompt(["neg_no_extra_fx"])
    assert '"bloom_opacity": 0.16' in p
    assert '"flash_brightness": 0.15' in p
    # per-shot neg conditional instruction present
    assert "このショットでnegを宣言する場合は" in p
    assert "neg_no_flashなら" in p
    # always-pass template examples
    assert '"zoom_endpoint_offset_s": 0.0' in p
    assert '"zoom_endpoint_offset_s": -0.4' not in p
    assert "slow_usage判定は" in p
    # neg_no_flash zeroes template numerics
    p2 = _prompt(["neg_no_flash"])
    assert '"bloom_opacity": 0,' in p2
    # neg_no_shake removes shake candidates from template
    p3 = _prompt(["neg_no_shake"])
    assert "shake_translate_x" not in p3.split(
        "camera_kill_moment")[1].split("secondary")[0]
    assert '"emphasis_primary": "push_in|color|blur|glow|none"' in p3
    # fx_glow_soft (converts to bloom_burst) banned
    assert "fx_glow_soft" in ad.neg_banned_techniques(
        ["neg_no_flash"])
    assert ad.neg_conflicts(
        _row(neg=["neg_no_flash"],
             techniques=["push_in_cam", "fx_glow_soft"]),
        []) != []


ANALYSIS = {"duration": 90.0, "bpm": 120.0,
            "beats": [float(i) for i in range(91)],
            "downbeats": [float(i) for i in range(0, 91, 4)],
            "energy_curve": [0.3] * 100 + [0.9] * 40
            + [0.4] * 40}
KILLS = [{"time": 100.0 + 100 * i, "skillshot": i == 3,
          "multi_kill_count": 1, "killer": "LeeSin",
          "victim": f"V{i}"} for i in range(4)]
CFG = {"target_duration_seconds": (20.0, 40.0),
       "ai_director": True, "ai_required": True}
GLOBAL = {
    "mood": "hot", "music_start": 40.0,
    "music_duration": 24.0, "kill_order": [0, 1, 2, 3],
    "kill_order_reasons": [
        {"kill_index": 0, "role": "intro",
         "reason": "intro reason"},
        {"kill_index": 1, "role": "build",
         "reason": "build reason"},
        {"kill_index": 2, "role": "climax",
         "reason": "climax reason"},
        {"kill_index": 3, "role": "outro",
         "reason": "outro reason"}],
    "music_interpretation": {"climax_time": 55.0,
                             "drop_time": 48.0,
                             "structure": "x"},
    "edit_plan": [{"shot_duration_seconds": 6.0,
                   "pre_kill_seconds": 4.0,
                   "transition_seconds": 0.0,
                   "cut_on": "beat", "kill_on": "beat",
                   "transition_in": "cut",
                   "source": "replay"} for _ in range(4)],
    "output_plan": {"bgm_volume": 0.8, "game_volume": 0.5,
                    "beat_pulse": 0.3},
    "neg_profile": [],
    "dominant_color_plan": ["gold", "violet", "cyan",
                            "orange"],
    "finale_style": "climax", "total_pass_budget": 6,
    "reason": "g"}


def _master_key():
    return ad._cache_key({"master": {
        "duration": 90.0, "bpm": 120.0,
        "energy": ad._summarize_energy(
            ANALYSIS["energy_curve"], 24),
        "downbeats": [round(float(d), 2)
                      for d in ANALYSIS["downbeats"][:80]],
        "kills": [[k["time"], k["skillshot"], 1,
                   k["killer"], k["victim"]] for k in KILLS],
        "preselected": None,
        "target": str(CFG["target_duration_seconds"])}})


def test_checkpoint_roundtrip_and_invalidation(tmp_path):
    with mock.patch.object(ad, "_cache_dir",
                           return_value=tmp_path):
        assert ad._checkpoint_set(
            "key221", {"global_result": {"a": 1},
                       "shots": [_row()]})
        ck = ad._checkpoint_get("key221")
        assert ck["shots"][0]["camera_preset"] == "push_in"
        # different determining inputs -> different key -> miss
        assert ad._checkpoint_get("otherkey") is None
        # tampered header -> miss, never silent reuse
        p = tmp_path / "key221.checkpoint.json"
        data = json.loads(p.read_text(encoding="utf-8"))
        data["_checkpoint_header"]["inputs"]["model"] = "x"
        p.write_text(json.dumps(data), encoding="utf-8")
        assert ad._checkpoint_get("key221") is None


def test_checkpoint_resume_reuses_finished_shots(tmp_path):
    shots = [
        _row(dominant_color="gold"),
        _row(dominant_color="violet",
             camera_preset="orbit_left",
             viewpoint_sequence=["orbit_left"],
             kill_effect="ca_pulse",
             skillshot_color="violet",
             transition_mask="blur_mask",
             zoom_type="snap_cut",
             zoom_endpoint_timing="beat",
             merihari_profile="push_hold_pull",
             merihari_push_seconds=0.35,
             techniques=["orbit", "fx_skill_aura"])]
    answers = [
        {"shots": [_row(
            dominant_color="cyan",
            camera_preset="high_crane",
            viewpoint_sequence=["high_crane"],
            kill_effect="edge_pop", skillshot_color="cyan",
            transition_mask="zoom_mask",
            zoom_type="slow_push",
            zoom_endpoint_timing="post_kill",
            zoom_endpoint_offset_s=0.5,
            merihari_profile="continuous_push",
            merihari_hold_before_s=0.1,
            merihari_push_seconds=0.9,
            techniques=["high_crane_cam", "fx_edge_pop"])]},
        {"shots": [_row(
            dominant_color="orange",
            camera_preset="low_hero",
            viewpoint_sequence=["low_hero"],
            kill_effect="radial_blur",
            skillshot_color="orange",
            transition_mask="whip_mask",
            zoom_type="pull_back_reveal",
            zoom_endpoint_timing="approach_end",
            zoom_endpoint_offset_s=-0.4,
            merihari_profile="hold_only",
            techniques=["low_angle", "fx_radial_blur"],
            tier="hot")]}]
    logs = []
    prompts = []

    def fake_ask(prompt, *a, **kw):
        prompts.append(prompt)
        return answers.pop(0) if answers else {"shots": [_row()]}

    with mock.patch.object(ad, "_cache_dir",
                           return_value=tmp_path), \
            mock.patch.object(ad, "_cache_get",
                              return_value=None), \
            mock.patch.object(ad, "_cache_set"), \
            mock.patch.object(ad, "_unload_ollama"):
        assert ad._checkpoint_set(_master_key(), {
            "global_result": copy.deepcopy(GLOBAL),
            "shots": copy.deepcopy(shots)})
        with mock.patch.object(ad, "_ask_ollama",
                               side_effect=fake_ask):
            plan = ad.ask_ai_master_plan(
                ANALYSIS, KILLS, CFG, progress=logs.append)
    assert plan is not None
    assert plan["kill_order"] == [0, 1, 2, 3]
    assert len(plan["shots"]) == 4
    assert any("reused_shots=2/4" in l for l in logs)
    # global plan was NOT re-asked
    assert not any("全体構成のみ" in p for p in prompts)


def test_progress_failure_budget_circuit(tmp_path):
    p = StageProgress(tmp_path / "m.mp4", attempt=2,
                      total_budget_s=0.01)
    p.start("ai_master")
    snap = p.message("[AI-MASTER] shot-001 attempt=0")
    assert snap["run_id"] and snap["pid"]
    assert snap["budget"]["total_s"] == 0.01
    assert snap["budget"]["stage_budget_s"] == 420
    assert snap["last_progress_at"]
    # same error x3 opens circuit
    for i in range(3):
        p.message(f"[RENDER] shot-00{i} attempt={i} failed "
                  "ffmpeg exit 1")
    snap = p.message("[AI-MASTER] shot-002")
    assert snap["circuit_open"] is True
    assert snap["repeated_errors"]
    # degraded recorded, never silent
    snap = p.degraded_note("bgm_only", "game audio missing")
    assert snap["degraded"][-1]["kind"] == "bgm_only"
    # failure is recorded, not left running
    snap = p.fail("RuntimeError: boom")
    assert snap["status"] == "failed"
    assert "boom" in snap["error"]
    data = json.loads(p.json_path.read_text(encoding="utf-8"))
    assert data["status"] == "failed"
    # finish is idempotent: first verdict stands
    snap2 = p.finish("done")
    assert snap2["status"] == "failed"
