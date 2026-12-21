"""fix141: single-encode, pipeline, shared decode,
critic batch, prompt compression, trajectory speed."""
import inspect
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc
from montage_studio import ai_director as ad
from montage_studio import video_critic as vc
from montage_studio import replay_film as rf


def test_ramp_segments_shared():
    ramp = {"segments": [
        {"start": 0, "end": 2, "speed": 1.1},
        {"start": 2, "end": 4, "speed": 0.8}]}
    segs = oc._ramp_segments(ramp, 4.0, 4.0)
    assert len(segs) == 2
    parts = oc._ramp_filter_parts(segs, 60, True, 4.0)
    assert any("concat=n=2" in p for p in parts)


def test_single_encode_wired():
    src = inspect.getsource(oc._render_one_shot_worker)
    assert "ramp=shot.get" in src
    assert "SINGLE-ENCODE" in src
    assert "fallback two-step" in src
    base = inspect.getsource(oc._render_shot_base)
    assert "MONTAGE_SINGLE_ENCODE" in base


def test_pipeline_wired():
    src = inspect.getsource(oc._film_3d_shots_impl)
    assert "MONTAGE_PIPELINE" in src
    assert "_prerender_futures" in src
    rend = inspect.getsource(oc.render_final_mp4)
    assert "PIPELINE" in rend
    assert "_shot_render_hash" in rend


def test_shared_decode():
    assert callable(oc._shared_decode)
    src = inspect.getsource(oc._shared_decode)
    assert "blackdetect" in src and "format=gray" in src
    assert "MONTAGE_SHARED_DECODE" in src


def test_critic_batch():
    assert callable(vc.extract_all_shot_frames)
    src = inspect.getsource(vc._critic_round_impl)
    assert "extract_all_shot_frames" in src


def test_prompt_compression():
    text = ad.featured_catalog_text([], set(), "climax", 0, 0.9,
                                    progress=lambda *a: None)
    assert "featured" in text
    # conflict pairs limited to featured-touching pairs
    assert len(text) < 6000


def test_trajectory_speed():
    src = inspect.getsource(rf._sample_with_selection)
    assert "MONTAGE_TRAJ_SPEED" in src
    src2 = inspect.getsource(rf.sample_trajectory)
    assert "軌道密度不足" in src2


def test_env_guards_documented():
    for name in ("MONTAGE_SINGLE_ENCODE", "MONTAGE_PIPELINE",
                 "MONTAGE_SHARED_DECODE"):
        assert name in inspect.getsource(oc)


def test_game_audio_loudnorm():
    src = inspect.getsource(oc._mix_bgm_with_game_audio)
    assert "loudnorm=I=-18" in src
    assert "GAME-AUDIO" in src
    assert "game_vol" in src
