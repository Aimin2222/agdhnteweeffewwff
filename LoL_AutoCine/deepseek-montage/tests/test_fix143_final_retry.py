"""fix143: final xfade/grade GPU crash -> CPU-safe retry.

montage_30 retry: _xfade_chain died with ffmpeg access
violation 3221225477 in h264_nvenc and killed the whole
generation.  Shot renders already had a CPU-safe retry
(fix138); the final chain had none.
"""
import contextlib
import io
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from montage_studio import one_click as oc


def test_final_retry_cpu_safe():
    calls = []

    def fake_impl(clips, out, fade, **kw):
        calls.append(kw.get("cpu_safe"))
        if not kw.get("cpu_safe"):
            raise RuntimeError(
                "ffmpeg exit 3221225477 h264_nvenc")
        Path(str(out)).write_bytes(b"x")
        return "ok"

    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(oc, "_xfade_chain_impl",
                              fake_impl):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = oc._xfade_chain(
                [("a.mp4", 4.0)],
                Path(td) / "final.mp4", 0.15)
    assert result == "ok"
    assert calls == [False, True]
    assert "[FINAL-RENDER-RETRY]" in buf.getvalue()


def test_final_no_retry_on_success():
    calls = []
    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(
                oc, "_xfade_chain_impl",
                lambda *a, **kw: calls.append(
                    kw.get("cpu_safe"))):
        oc._xfade_chain([("a.mp4", 4.0)],
                        Path(td) / "f.mp4", 0.15)
    assert calls == [False]


def test_cpu_safe_encoder_is_libx264():
    cmds = []
    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(oc, "_run", cmds.append), \
            mock.patch.object(
                oc, "_probe_video_info",
                lambda p: {"width": 1920, "height": 1080,
                           "fps": 60, "duration": 8.0}), \
            mock.patch.object(
                oc, "_gpu_state",
                lambda *a, **k: {"nvenc": True}):
        oc._xfade_chain_impl(
            [("a.mp4", 4.0), ("b.mp4", 4.0)],
            Path(td) / "f.mp4", 0.15, cpu_safe=True)
    flat = " ".join(str(c) for cmd in cmds for c in cmd)
    assert "libx264" in flat
    assert "h264_nvenc" not in flat
    assert "cuda" not in flat
    assert "scale_cuda" not in flat


def test_prerender_executor_waits():
    src = Path(oc.__file__).read_text(encoding="utf-8")
    assert "_pexec.shutdown(wait=True)" in src
    assert "_pexec.shutdown(wait=False)" not in src


if __name__ == "__main__":
    test_final_retry_cpu_safe()
    test_final_no_retry_on_success()
    test_cpu_safe_encoder_is_libx264()
    test_prerender_executor_waits()
    print("fix143 tests 4/4 OK")
