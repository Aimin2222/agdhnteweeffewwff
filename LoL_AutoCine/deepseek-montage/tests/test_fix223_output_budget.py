"""fix223: per-shot output budget must not truncate tail fields.

montage_57 attempts 1-4: shot-001 repeatedly missing
push_in_*/merihari fields (schema tail) after fix220 lowered
num_predict 800->600; one attempt also JSON-truncated.
"""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..")


def test_per_shot_num_predict_at_least_1000():
    src = open(os.path.join(
        ROOT, "montage_studio", "ai_director.py"),
        encoding="utf-8").read()
    marker = 'phase=shot-{i + 1:03d} '
    idx = src.index(marker)
    window = src[max(0, idx - 600):idx]
    assert "num_predict=1000" in window, window
