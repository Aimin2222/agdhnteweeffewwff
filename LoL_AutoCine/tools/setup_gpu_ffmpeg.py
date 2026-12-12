"""Install one checksum-pinned BtbN Windows FFmpeg build (ffmpeg.exe and ffprobe.exe), leaving bundled FFmpeg intact."""
from pathlib import Path
import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0,str(ROOT))
from core.gpu_binary import (GPU_BUILD_URL, GPU_ARCHIVE_SHA256, GPU_CACHE,
                             sha256_file, verified_gpu_binary)


def _find_binary(z, name):
    """Find the single bounded bin/<name> in the archive, or raise."""
    matches = [i for i in z.infolist() if i.filename.endswith(f'/bin/{name}')]
    if len(matches) != 1 or not 0 < matches[0].file_size < 250*1024*1024:
        raise RuntimeError(f'Archive has no unique bounded {name}')
    return matches[0]


def _extract_binary(z, info, stage, name):
    """Copy one bin/<name> into the staging dir; return (path, sha256)."""
    dest = stage / name
    with z.open(info) as source, dest.open('wb') as out:
        shutil.copyfileobj(source, out)
    with dest.open('rb') as executable:
        header = executable.read(2)
    if header != b'MZ':
        raise RuntimeError(f'{name} is not a Windows executable')
    return dest, sha256_file(dest)


def install_archive(archive, cache=GPU_CACHE):
    archive, cache = Path(archive), Path(cache)
    if sha256_file(archive) != GPU_ARCHIVE_SHA256:
        raise RuntimeError('GPU FFmpeg archive checksum mismatch; nothing installed')
    target = cache/GPU_ARCHIVE_SHA256
    if target.exists():
        raise RuntimeError('Existing GPU build directory is preserved; use its verified installation or a new folder')
    with zipfile.ZipFile(archive) as z:
        ffmpeg_info = _find_binary(z, 'ffmpeg.exe')
        ffprobe_info = _find_binary(z, 'ffprobe.exe')
        cache.mkdir(parents=True,exist_ok=True)
        # Only copy the exact binaries and license text, never arbitrary archive paths.
        with tempfile.TemporaryDirectory(prefix='install-',dir=cache) as folder:
            stage = Path(folder)
            binary, binary_hash = _extract_binary(z, ffmpeg_info, stage, 'ffmpeg.exe')
            probe_bin, probe_hash = _extract_binary(z, ffprobe_info, stage, 'ffprobe.exe')
            licenses = [i for i in z.infolist() if i.filename.rsplit('/',1)[-1] in ('LICENSE.txt','LICENSE','COPYING.GPLv3')]
            for i, item in enumerate(licenses):
                if item.file_size < 1024*1024:
                    (stage/f'LICENSE_{i}.txt').write_bytes(z.read(item))
            # Validate required filters and encoder registrations before activation.
            result = subprocess.run([str(binary),'-hide_banner','-filters'],capture_output=True,text=True,timeout=20)
            if result.returncode or 'program_opencl' not in result.stdout or 'avgblur_opencl' not in result.stdout:
                raise RuntimeError('This FFmpeg cannot run the required OpenCL filters')
            enc = subprocess.run([str(binary),'-hide_banner','-encoders'],capture_output=True,text=True,timeout=20)
            if enc.returncode or 'h264_nvenc' not in enc.stdout or 'libx264' not in enc.stdout:
                raise RuntimeError('Required NVENC/CPU encoders are missing')
            stage.rename(target)
        info = {'archive_sha256':GPU_ARCHIVE_SHA256,'exe_sha256':binary_hash,
                'ffprobe_sha256':probe_hash,'source':GPU_BUILD_URL}
        marker = cache/'installed.json.tmp'
        marker.write_text(json.dumps(info,indent=2)+'\n',encoding='utf-8')
        marker.replace(cache/'installed.json')
    return target/'ffmpeg.exe'


def needs_gpu_install(system_ready, gpu_ready):
    """fix36-E: install the pinned GPU build unless it is present.

    A system FFmpeg on PATH no longer skips the install: PATH may
    point at a new build whose nv-codec-headers demand driver 610,
    which Pascal GPUs (GTX 1070 Ti, 580-series ceiling) can never
    install, so NVENC silently dies while the pinned BtbN 8.1.4
    cache (driver floor 570) would have worked.  ``system_ready``
    only decides whether a failed install may fall back to the
    system FFmpeg instead of stopping the app.
    """
    return not gpu_ready


def _system_ffmpeg_ready():
    """True when ffmpeg.exe and ffprobe.exe are both usable already.

    Checks the system PATH first, then C:\\ffmpeg\\bin on Windows.
    """
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return True
    if sys.platform == "win32":
        base = Path("C:/ffmpeg/bin")
        if (base / "ffmpeg.exe").is_file() and (base / "ffprobe.exe").is_file():
            return True
    return False


def setup():
    if sys.platform != 'win32':
        raise RuntimeError('GPU FFmpeg setup is for Windows; the current bundled FFmpeg is unchanged')
    existing = verified_gpu_binary()
    system_ready = _system_ffmpeg_ready()
    if not needs_gpu_install(system_ready, bool(existing)):
        print('[GPU] Verified OpenCL FFmpeg ready:', existing)
        return
    if system_ready:
        print('[GPU] ffmpeg/ffprobe exist on PATH, but the pinned GPU '
              'build is missing; installing it so NVENC keeps working '
              'on older GPUs (a new PATH build can demand a driver '
              'they cannot install).')
    print('[GPU] Downloading a checksum-pinned BtbN FFmpeg build (~190 MB).',flush=True)
    try:
        with tempfile.TemporaryDirectory(prefix='autocine-ffmpeg-download-') as folder:
            archive = Path(folder)/'ffmpeg.zip'
            request = urllib.request.Request(GPU_BUILD_URL,headers={'User-Agent':'LoL-AutoCine-GPU-Setup'})
            total = 0
            with urllib.request.urlopen(request,timeout=60) as response, archive.open('wb') as out:
                for chunk in iter(lambda: response.read(1024*1024), b''):
                    total += len(chunk)
                    if total > 350*1024*1024:
                        raise RuntimeError('Unexpectedly large GPU FFmpeg download')
                    out.write(chunk)
                    if total % (10*1024*1024) < len(chunk):
                        print(f'[GPU] {total//1048576} MB downloaded',flush=True)
            binary = install_archive(archive)
    except Exception as e:
        if not system_ready:
            raise
        # Never stop the app over the optional GPU build when a
        # system FFmpeg exists: production falls back to CPU
        # encoding, and the next launch retries the install.
        print('[GPU] GPU FFmpeg install failed:', e)
        print('[GPU] Continuing with the system ffmpeg/ffprobe; '
              'NVENC may be unavailable and CPU encoding will be used.')
        return
    print('[GPU] Installed verified FFmpeg:',binary)
    print('[GPU] Hardware execution is checked by the app. CPU fallback remains available.')


if __name__ == '__main__':
    try:
        setup()
    except Exception as e:
        print('[GPU] Setup failed:',e,file=sys.stderr)
        print('[GPU] Original START.bat and bundled FFmpeg remain available.',file=sys.stderr)
        sys.exit(1)

