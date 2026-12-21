"""fix142: crop zoom expressions must not contain `t`.

montage_30 regression: fix140 crop+scale zoom converted
in_time -> t, but ffmpeg crop w/h/x/y expressions have no
`t` variable.  Every camera_pulse shot (4-6) failed with
frame=0/no packets, was excluded, and then the grade zoom
breath in _xfade_chain failed the same way, killing the
whole render.  in_time must become (n/fps).
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc


def _pulse_z():
    return ("(1.0+0.05*clip(in/200,0,1)*clip(in/200,0,1))"
            "+0.012*" + oc._pulse_env_expr("in_time", -1.234,
                                           0.440))


def test_crop_zoom_no_t_variable():
    os.environ.pop("MONTAGE_ZOOM_MODE", None)
    vf = oc._zoom_filter(_pulse_z(), "0", "0", 1920, 1080, 60)
    assert vf.startswith("crop=")
    assert not re.search(r"(?<![A-Za-z_])t(?![A-Za-z_])", vf), vf
    assert "(n/60.000)" in vf


def test_crop_zoom_shake_no_t_variable():
    shake = "5.00*exp(-pow((in_time-2.000)/0.14,2))*sin(in_time*40.0)"
    vf = oc._zoom_filter("1.05", shake, shake, 1920, 1080, 60)
    assert not re.search(r"(?<![A-Za-z_])t(?![A-Za-z_])", vf), vf


def test_zoompan_mode_unchanged():
    os.environ["MONTAGE_ZOOM_MODE"] = "zoompan"
    try:
        vf = oc._zoom_filter(_pulse_z(), "0", "0", 1920, 1080, 60)
        assert "zoompan=" in vf
        assert "in_time" in vf
    finally:
        os.environ.pop("MONTAGE_ZOOM_MODE", None)


def test_grade_zoom_breath_no_t_variable():
    cfg = oc._sanitize_cfg({})
    beats = [i * 0.44 for i in range(100)]
    parts, label, _bp = oc._grade_filter_parts(
        cfg, beats, 60, "[vf]")
    joined = ";".join(parts)
    if "crop=" in joined:
        assert not re.search(
            r"(?<![A-Za-z_])t(?![A-Za-z_])",
            joined.split("crop=", 1)[1]), joined
