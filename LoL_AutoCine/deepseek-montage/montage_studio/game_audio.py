"""fix145: LoL-only game audio via WASAPI process loopback.

Aimin explicitly rejected system-wide loopback (notifications and
other apps would be mixed in): only the League of Legends game
process sound may enter the montage.  This module captures that
one process tree with ActivateAudioInterfaceAsync +
AUDIOCLIENT_ACTIVATION_TYPE_PROCESS_LOOPBACK (Windows 10 2004+),
using comtypes (already present on the PC) instead of adding a
new dependency.  No system-wide fallback exists here by design.

Capture runs on its own thread (GetBuffer/ReleaseBuffer only);
a writer thread drains a bounded queue to a WAV file, filling
silence gaps from wall-clock timestamps so the file stays aligned
with the filming timeline.  The caller trims the segment that
matches the filmed shot window using replay-time anchors.
"""
import os
import queue
import struct
import threading
import time
import wave
from pathlib import Path

LOL_GAME_PROCESS = "league of legends.exe"
SAMPLE_RATE = 48000
CHANNELS = 2
SAMPLE_WIDTH = 2  # 16-bit PCM


def find_lol_game_pid(processes=None):
    """PID of the LoL *game* process (not the client UX).

    processes: optional iterable of (pid, name) for tests.
    Returns int pid or None.
    """
    if processes is None:
        try:
            import psutil
            processes = [
                (p.info.get("pid"), p.info.get("name"))
                for p in psutil.process_iter(["pid", "name"])]
        except Exception:
            processes = _tasklist_processes()
    for pid, name in processes or []:
        if not isinstance(name, str):
            continue
        if name.strip().lower() == LOL_GAME_PROCESS:
            try:
                pid = int(pid)
            except (TypeError, ValueError):
                continue
            if pid > 0:
                return pid
    return None


def _tasklist_processes():
    """psutil-free fallback: parse `tasklist` CSV output."""
    import subprocess
    try:
        out = subprocess.run(
            ["tasklist", "/fo", "csv", "/nh"],
            capture_output=True, text=True, timeout=15)
    except Exception:
        return []
    rows = []
    for line in (out.stdout or "").splitlines():
        parts = [p.strip().strip('"') for p in line.split('","')]
        if len(parts) >= 2:
            rows.append((parts[1].strip('"'), parts[0].strip('"')))
    return rows


def resolve_game_audio_mode(recording_has_audio=False, pid=None,
                            capture_available=False):
    """Mode resolution (pure, unit-tested).

    dor.gg/recording audio wins when it exists (exact kill-time
    sync); otherwise LoL process loopback when the game process
    and the capture backend are available; otherwise explicit
    bgm_only.  Never system-wide loopback.
    """
    if recording_has_audio:
        return "dor_sync"
    if pid and capture_available:
        return "process_loopback"
    return "bgm_only"


def capture_available():
    """True when the process-loopback backend can run here."""
    if os.name != "nt":
        return False
    try:
        import comtypes  # noqa: F401
    except Exception:
        return False
    return True


def _pcm_rms(pcm):
    if not pcm or len(pcm) < 2:
        return 0.0
    n = len(pcm) // 2
    vals = struct.unpack("<%dh" % n, pcm[:n * 2])
    if not vals:
        return 0.0
    return (sum(v * v for v in vals) / len(vals)) ** 0.5


class ProcessLoopbackCapture:
    """Capture one process tree's audio to a WAV file.

    start() begins capture (returns False with .error set when
    unavailable); stop() finishes and returns a diag dict with
    pid, wall-clock start, duration, bytes and RMS (RMS ~0 means
    game volume 0 / muted: caller warns and falls back).
    """

    def __init__(self, pid, out_wav, progress=print):
        self.pid = int(pid)
        self.out_wav = str(out_wav)
        self.progress = progress
        self.error = ""
        self.started_wall = None
        self.stopped_wall = None
        self._stop = threading.Event()
        self._queue = queue.Queue(maxsize=512)
        self._capture_thread = None
        self._writer_thread = None
        self._bytes = 0
        self._rms_sum = 0.0
        self._rms_n = 0
        self._dropped = 0

    def start(self):
        if os.name != "nt":
            self.error = "not_windows"
            return False
        try:
            import comtypes  # noqa: F401
        except Exception as exc:
            self.error = f"comtypes_missing:{exc}"
            return False
        Path(self.out_wav).parent.mkdir(parents=True,
                                        exist_ok=True)
        self.started_wall = time.monotonic()
        self._writer_thread = threading.Thread(
            target=self._writer, daemon=True,
            name="game-audio-writer")
        self._capture_thread = threading.Thread(
            target=self._capture, daemon=True,
            name="game-audio-capture")
        self._writer_thread.start()
        self._capture_thread.start()
        # Give activation a moment to fail fast so the caller can
        # log bgm_only instead of filming in false hope.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self.error:
                self.stop()
                return False
            if self._bytes > 0:
                break
            time.sleep(0.05)
        if self.error:
            self.stop()
            return False
        return True

    def stop(self):
        # fix150: audio capture must never block filming.
        # Bounded join (2s/thread, daemon threads); a hung
        # capture is reported and filming continues bgm_only.
        self._stop.set()
        for t in (self._capture_thread, self._writer_thread):
            if t is not None:
                t.join(timeout=2.0)
                if t.is_alive():
                    self.error = (self.error or
                                  f"stop_join_timeout:{t.name}")
                    try:
                        self.progress(
                            "  [GAME_AUDIO] stop join timeout "
                            f"thread={t.name} (continuing)")
                    except Exception:
                        pass
        self.stopped_wall = time.monotonic()
        dur = 0.0
        if self.started_wall is not None:
            dur = max(0.0, self.stopped_wall - self.started_wall)
        rms = (self._rms_sum / self._rms_n) if self._rms_n else 0.0
        return {
            "pid": self.pid,
            "path": self.out_wav,
            "started_wall": self.started_wall,
            "duration_s": round(dur, 3),
            "bytes": self._bytes,
            "rms": round(rms, 1),
            "dropped_chunks": self._dropped,
            "error": self.error,
            # fix146: quiet (-60..-45 dBFS, montage_32) is
            # not silent; loudnorm in the mix raises it.
            "silent": bool(self._bytes and rms < 8.0),
        }

    # -- writer thread: bounded queue -> WAV, silence-filled --
    def _writer(self):
        frame_bytes = CHANNELS * SAMPLE_WIDTH
        bytes_per_s = SAMPLE_RATE * frame_bytes
        written = 0
        try:
            with wave.open(self.out_wav, "wb") as wf:
                wf.setnchannels(CHANNELS)
                wf.setsampwidth(SAMPLE_WIDTH)
                wf.setframerate(SAMPLE_RATE)
                while not self._stop.is_set() or \
                        not self._queue.empty():
                    try:
                        ts, pcm = self._queue.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if self.started_wall is not None:
                        # Align to wall clock: pad silence up to
                        # this chunk's timestamp (WASAPI returns
                        # no data while the game is silent).
                        target = int((ts - self.started_wall)
                                     * bytes_per_s)
                        target -= target % frame_bytes
                        if target > written:
                            pad = target - written
                            wf.writeframes(b"\x00" * pad)
                            written += pad
                    if pcm:
                        pcm = pcm[:len(pcm) - (len(pcm)
                                                % frame_bytes)]
                        wf.writeframes(pcm)
                        written += len(pcm)
                        self._bytes += len(pcm)
                        self._rms_sum += _pcm_rms(pcm)
                        self._rms_n += 1
        except Exception as exc:  # never break filming
            if not self.error:
                self.error = f"writer:{type(exc).__name__}:{exc}"

    # -- capture thread: WASAPI process loopback only --
    def _capture(self):
        try:
            self._capture_impl()
        except Exception as exc:
            if not self.error:
                self.error = (f"capture:{type(exc).__name__}:"
                              f"{exc}")[:300]

    def _capture_impl(self):
        import ctypes
        from ctypes import (POINTER, Structure, byref, c_long,
                            c_ubyte, c_uint32, c_ushort, c_void_p,
                            cast, sizeof)
        import comtypes
        from comtypes import COMObject, GUID, IUnknown
        from comtypes.hresult import S_OK

        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        try:
            class IAgileObject(IUnknown):
                _iid_ = GUID(
                    "{94EA2B94-E9CC-49E0-C0FF-EE64CA8F5B90}")
                _methods_ = []

            class IActivateAudioInterfaceAsyncOperation(
                    IUnknown):
                _iid_ = GUID(
                    "{72A22D78-CDE4-431D-B8E8-859E70C5B90D}")
                _methods_ = [
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetActivateResult",
                        (["out"], POINTER(c_long),
                         "activateResult"),
                        (["out"], POINTER(POINTER(IUnknown)),
                         "activatedInterface")),
                ]

            class IActivateAudioInterfaceCompletionHandler(
                    IUnknown):
                _iid_ = GUID(
                    "{41D949AB-9862-444A-80F6-C261334DA5EB}")
                _methods_ = [
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "ActivateCompleted",
                        (["in"],
                         POINTER(
                             IActivateAudioInterfaceAsyncOperation),
                         "activateOperation")),
                ]

            class WAVEFORMATEX(Structure):
                _fields_ = [
                    ("wFormatTag", c_ushort),
                    ("nChannels", c_ushort),
                    ("nSamplesPerSec", c_uint32),
                    ("nAvgBytesPerSec", c_uint32),
                    ("nBlockAlign", c_ushort),
                    ("wBitsPerSample", c_ushort),
                    ("cbSize", c_ushort),
                ]

            class IAudioClient(IUnknown):
                _iid_ = GUID(
                    "{1CB9AD4C-DBFA-4c32-B178-C2F568A703B2}")
                _methods_ = [
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "Initialize",
                        (["in"], c_uint32, "shareMode"),
                        (["in"], c_uint32, "streamFlags"),
                        (["in"], ctypes.c_int64,
                         "hnsBufferDuration"),
                        (["in"], ctypes.c_int64,
                         "hnsPeriodicity"),
                        (["in"], POINTER(WAVEFORMATEX), "pFormat"),
                        (["in"], c_void_p, "audioSessionGuid")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetBufferSize",
                        (["out"], POINTER(c_uint32),
                         "numBufferFrames")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetStreamLatency",
                        (["out"], POINTER(ctypes.c_int64),
                         "latency")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetCurrentPadding",
                        (["out"], POINTER(c_uint32),
                         "numPaddingFrames")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "IsFormatSupported",
                        (["in"], c_uint32, "shareMode"),
                        (["in"], POINTER(WAVEFORMATEX), "pFormat"),
                        (["out"], POINTER(POINTER(WAVEFORMATEX)),
                         "closestMatch")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetMixFormat",
                        (["out"], POINTER(POINTER(WAVEFORMATEX)),
                         "deviceFormat")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetDevicePeriod",
                        (["out"], POINTER(ctypes.c_int64),
                         "defaultPeriod"),
                        (["out"], POINTER(ctypes.c_int64),
                         "minimumPeriod")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "Start"),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "Stop"),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "Reset"),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "SetEventHandle",
                        (["in"], c_void_p, "eventHandle")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetService",
                        (["in"], POINTER(GUID), "riid"),
                        (["out"], POINTER(POINTER(IUnknown)),
                         "service")),
                ]

            class IAudioCaptureClient(IUnknown):
                _iid_ = GUID(
                    "{C8ADBD64-E71E-48a0-A4DE-185C395CD317}")
                _methods_ = [
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetBuffer",
                        (["out"], POINTER(POINTER(c_ubyte)),
                         "data"),
                        (["out"], POINTER(c_uint32),
                         "numFramesAvailable"),
                        (["out"], POINTER(c_uint32), "flags"),
                        (["out"], POINTER(ctypes.c_uint64),
                         "devicePosition"),
                        (["out"], POINTER(ctypes.c_uint64),
                         "qpcPosition")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "ReleaseBuffer",
                        (["in"], c_uint32, "numFramesRead")),
                    comtypes.COMMETHOD(
                        [], comtypes.HRESULT, "GetNextPacketSize",
                        (["out"], POINTER(c_uint32),
                         "numFramesInNextPacket")),
                ]

            done = threading.Event()
            holder = {}

            class _Handler(COMObject):
                _com_interfaces_ = [
                    IActivateAudioInterfaceCompletionHandler,
                    IAgileObject]

                def ActivateCompleted(self, operation):
                    try:
                        hr, iface = operation.GetActivateResult()
                        holder["hr"] = hr
                        holder["iface"] = iface
                    except Exception as exc:
                        holder["error"] = str(exc)
                    finally:
                        done.set()
                    return S_OK

            class _ProcessLoopbackParams(Structure):
                _fields_ = [("TargetProcessId", c_uint32),
                            ("ProcessLoopbackMode", c_uint32)]

            class _ActivationParams(Structure):
                _fields_ = [
                    ("ActivationType", c_uint32),
                    ("ProcessLoopbackParams",
                     _ProcessLoopbackParams),
                ]

            class _Blob(Structure):
                _fields_ = [("cbSize", c_uint32),
                            ("pBlobData", c_void_p)]

            class _PropVariant(Structure):
                _fields_ = [("vt", c_ushort),
                            ("wReserved1", c_ushort),
                            ("wReserved2", c_ushort),
                            ("wReserved3", c_ushort),
                            ("blob", _Blob)]

            params = _ActivationParams()
            params.ActivationType = 1  # PROCESS_LOOPBACK
            params.ProcessLoopbackParams.TargetProcessId = \
                self.pid
            # INCLUDE_TARGET_PROCESS_TREE: LoL only, never the
            # whole system mix.
            params.ProcessLoopbackParams.ProcessLoopbackMode = 0
            pv = _PropVariant()
            pv.vt = 65  # VT_BLOB
            pv.blob.cbSize = sizeof(params)
            pv.blob.pBlobData = cast(byref(params), c_void_p)

            mmdevapi = ctypes.WinDLL("mmdevapi.dll")
            activate = mmdevapi.ActivateAudioInterfaceAsync
            activate.restype = c_long
            handler = _Handler()
            operation = POINTER(
                IActivateAudioInterfaceAsyncOperation)()
            hr = activate(
                "VAD\\Process_Loopback",
                byref(IAudioClient._iid_),
                byref(pv),
                handler.QueryInterface(
                    IActivateAudioInterfaceCompletionHandler),
                byref(operation))
            if hr < 0:
                raise OSError(
                    f"ActivateAudioInterfaceAsync hr=0x"
                    f"{hr & 0xFFFFFFFF:08X}")
            if not done.wait(timeout=5.0):
                raise TimeoutError("process loopback activation")
            if holder.get("error"):
                raise OSError(holder["error"])
            if holder.get("hr", 0) < 0 or not holder.get("iface"):
                raise OSError(
                    "process loopback activate result hr="
                    f"{holder.get('hr')}")
            client = holder["iface"].QueryInterface(IAudioClient)

            wfx = WAVEFORMATEX()
            wfx.wFormatTag = 1  # PCM
            wfx.nChannels = CHANNELS
            wfx.nSamplesPerSec = SAMPLE_RATE
            wfx.nAvgBytesPerSec = (SAMPLE_RATE * CHANNELS
                                   * SAMPLE_WIDTH)
            wfx.nBlockAlign = CHANNELS * SAMPLE_WIDTH
            wfx.wBitsPerSample = SAMPLE_WIDTH * 8
            wfx.cbSize = 0
            AUDCLNT_SHAREMODE_SHARED = 0
            AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
            client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_LOOPBACK,
                2_000_000, 0, byref(wfx), None)
            service = client.GetService(
                byref(IAudioCaptureClient._iid_))
            capture = service.QueryInterface(IAudioCaptureClient)
            client.Start()
            frame_bytes = CHANNELS * SAMPLE_WIDTH
            try:
                while not self._stop.is_set():
                    packet = capture.GetNextPacketSize()
                    if not packet:
                        time.sleep(0.005)
                        continue
                    data, frames, flags, _dev, _qpc = \
                        capture.GetBuffer()
                    try:
                        ts = time.monotonic()
                        if frames:
                            raw = ctypes.string_at(
                                cast(data, c_void_p).value,
                                frames * frame_bytes)
                            # AUDCLNT_BUFFERFLAGS_SILENT = 0x2
                            if flags & 0x2:
                                raw = b"\x00" * len(raw)
                            try:
                                self._queue.put_nowait((ts, raw))
                            except queue.Full:
                                self._dropped += 1
                    finally:
                        capture.ReleaseBuffer(frames)
            finally:
                try:
                    client.Stop()
                except Exception:
                    pass
        finally:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def trim_wav_segment(src_wav, dst_wav, start_s, duration_s):
    """Cut [start_s, start_s+duration_s) from a captured WAV.

    Pads with silence when the capture is shorter.  Returns
    (ok, rms) where rms is over the trimmed segment.
    """
    frame_bytes = CHANNELS * SAMPLE_WIDTH
    try:
        with wave.open(str(src_wav), "rb") as wf:
            rate = wf.getframerate()
            n = wf.getnframes()
            raw = wf.readframes(n)
    except Exception:
        return False, 0.0
    start_b = max(0, int(start_s * rate) * frame_bytes)
    want_b = max(0, int(duration_s * rate) * frame_bytes)
    seg = raw[start_b:start_b + want_b]
    if len(seg) < want_b:
        seg = seg + b"\x00" * (want_b - len(seg))
    try:
        with wave.open(str(dst_wav), "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(rate)
            wf.writeframes(seg)
    except Exception:
        return False, 0.0
    return True, _pcm_rms(seg)
