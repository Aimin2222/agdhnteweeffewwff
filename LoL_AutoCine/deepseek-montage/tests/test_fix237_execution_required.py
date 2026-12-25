"""fix237: montage_59 attempt1 (1223.7s) filming failure.

AI stage WARN-accepted shot-002 with problems=
[capture_passes, tier, lut, camera_track_target,
motion_blur, distance_band]; filming then hard-stopped
because replay_film requires ai_camera_track_target.
Root: a filming-execution field was in the warn marks.
Fix: execution-required fields are hard at the AI stage
(re-ask that shot only), checkpoint resume re-judges
only the hard-problem shots, render-hard enum fields
(lut/motion_blur/beat_effect/kill_effect) get the
fix235 dropped-incomplete escape, and a pre-filming
preflight fails named before any shot is filmed.
"""
import copy
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from montage_studio import ai_director as ad
from montage_studio import one_click as oc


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


M59_SHOT002 = [
    "shot-002:capture_passes", "shot-002:tier",
    "shot-002:lut", "shot-002:camera_track_target",
    "shot-002:motion_blur", "shot-002:distance_band"]


def test_m59_shot002_track_target_hard_rest_warn():
    hard, warn = ad.classify_validation_problems(
        M59_SHOT002, current_shot=2)
    assert hard == ["shot-002:camera_track_target"]
    assert warn == [p for p in M59_SHOT002
                    if "camera_track_target" not in p]


def test_execution_fields_hard_current_and_assembled():
    for field in ad.EXECUTION_REQUIRED_FIELDS237:
        prob = f"shot-002:{field}"
        hard, warn = ad.classify_validation_problems(
            [prob], current_shot=2)
        assert hard == [prob] and warn == [], field
        # assembled/cache classification: no current shot
        hard, warn = ad.classify_validation_problems([prob])
        assert hard == [prob] and warn == [], field
    assert ad.execution_required_problems237(
        M59_SHOT002) == ["shot-002:camera_track_target"]
    # repeat3/concentration are not the execution field
    hard, warn = ad.classify_validation_problems(
        ["shot-002:camera_preset_repeat3"],
        current_shot=2)
    assert hard == [] and len(warn) == 1


def test_correction_hint_names_track_values():
    hints = ad._correction_value_hints(
        ["shot-002:camera_track_target"])
    assert any("protagonist|victim|midpoint" in h
               for h in hints)


def test_render_hard_enums_dropped_flagged():
    row = _row(lut=None, motion_blur=None,
               beat_effect=None, kill_effect=None,
               techniques=["push_in_cam", "orbit"])
    plan = {"shots": [{"shot_id": "shot-002"}]}
    ad._validate_and_apply(plan, {"shots": [
        dict(row, shot_id="shot-002")]})
    shot = plan["shots"][0]
    dropped = shot["ai_presentation_dropped_incomplete"]
    for f in ("ai_lut", "ai_motion_blur",
              "ai_beat_effect", "ai_kill_effect"):
        assert f in dropped, dropped
    # filming field still applied, never dropped
    assert shot["ai_camera_track_target"] == "protagonist"


def test_filming_preflight_names_holes():
    ok = {"shot_id": "shot-001",
          "ai_camera_track_target": "midpoint",
          "ai_target_focus": {"killer": 0.5, "victim": 0.5},
          "ai_target_focus_fallback": ["killer_only"],
          "ai_camera_preset": "push_in"}
    bad = dict(ok, shot_id="shot-002")
    del bad["ai_camera_track_target"]
    assert oc.filming_execution_problems237([ok]) == []
    assert oc.filming_execution_problems237(
        [ok, bad]) == ["shot-002:camera_track_target"]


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


def _shot2_row():
    return _row(dominant_color="violet",
                camera_preset="orbit_left",
                viewpoint_sequence=["orbit_left"],
                kill_effect="ca_pulse",
                skillshot_color="violet",
                transition_mask="blur_mask",
                zoom_type="snap_cut",
                zoom_endpoint_timing="beat",
                zoom_endpoint_offset_s=0.5,
                merihari_profile="continuous_push",
                merihari_hold_before_s=0.1,
                merihari_push_seconds=0.9,
                techniques=["orbit", "fx_skill_aura"])


def test_checkpoint_rejudges_only_missing_shot(tmp_path):
    bad2 = _shot2_row()
    for f in ("capture_passes", "tier", "lut",
              "camera_track_target", "motion_blur",
              "distance_band"):
        bad2.pop(f, None)
    shots = [
        _row(dominant_color="gold"),
        bad2,
        _row(dominant_color="cyan",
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
             techniques=["high_crane_cam", "fx_edge_pop"]),
        _row(dominant_color="orange",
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
             tier="hot")]
    logs, prompts = [], []

    def fake_ask(prompt, *a, **kw):
        prompts.append(prompt)
        return {"shots": [_shot2_row()]}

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
    assert plan is not None, logs[-5:]
    assert len(plan["shots"]) == 4
    # exactly one AI call: the missing shot only
    assert len(prompts) == 1, len(prompts)
    assert any("rejudge only shots=[2]" in l for l in logs)
    assert plan["shots"][1]["camera_track_target"] == \
        "protagonist"
    # valid checkpoint shots stand unchanged
    assert [s["camera_preset"] for s in plan["shots"]] == [
        "push_in", "orbit_left", "high_crane", "low_hero"]
