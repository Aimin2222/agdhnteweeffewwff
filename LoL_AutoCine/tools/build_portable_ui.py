"""Build the real AutoCine UI comparison EXE and its isolated WGC worker.

Run with the project's Windows virtualenv. The native audio helper is an
explicit input because it is built separately with MSVC from tools/native_audio.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import ssl
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

APP = Path(__file__).resolve().parents[1]


def run(*args: str) -> None:
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", *args],
                   cwd=APP, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def copy_tree(source: Path, destination: Path) -> None:
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def make_zip(folder: Path, target: Path) -> None:
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1, allowZip64=True) as archive:
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(folder.parent))
    with zipfile.ZipFile(target) as archive:
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"ZIP CRC failed: {bad}")


def validate_bundle(bundle: Path) -> None:
    required = (
        "LoL_AutoCine.exe",
        "LoL_AutoCine_UI29.exe",
        "LoL_AutoCine_Capture.exe",
        "_internal/VERSION.txt",
        "_internal/assets/work_kill_assets/catalog.json",
        "_internal/tools/bin/lol_audio_helper.exe",
        "_internal/ui/comparison7_screens.json",
        "_internal/design/ui/ui_rethink_20261021/ui7.css",
        "_internal/design/ui/ui29_legacy/legacy.css",
        "_internal/design/ui/ui29_legacy/reconstructed.css",
        "_internal/ui/audit29_client.js",
        "_internal/ui/comparison_detail.css",
    )
    missing = [name for name in required if not (bundle / name).is_file()]
    ffmpeg = list((bundle / "_internal" / "imageio_ffmpeg" / "binaries").glob("ffmpeg-*.exe"))
    if not ffmpeg:
        missing.append("_internal/imageio_ffmpeg/binaries/ffmpeg-*.exe")
    if missing:
        raise RuntimeError("Portable bundle missing required files: " + ", ".join(missing))
    design = bundle / "_internal" / "design" / "ui" / "ui_rethink_20261021"
    excluded = [path.name for path in design.iterdir()
                if path.name.startswith(("A_", "B_", "C_", "D_", "F_"))]
    if excluded or (bundle / "_internal/design/ui/implementation_audit_29_20261021").exists():
        raise RuntimeError("Excluded candidate data leaked into portable bundle: " + ", ".join(excluded))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audio-helper", type=Path, required=True, help="MSVC-built lol_audio_helper.exe")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--package-only", action="store_true", help="Reuse already built EXEs")
    parser.add_argument("--skip-exe-smoke", action="store_true",
                        help="Do not launch Windows GUI executables on a shared desktop")
    parser.add_argument("--webview2-fixed-folder", type=Path,
                        help="Optional extracted official WebView2 Fixed Version folder")
    args = parser.parse_args()
    helper = args.audio_helper.resolve()
    if not helper.is_file() or helper.name.lower() != "lol_audio_helper.exe":
        parser.error("--audio-helper must point to an existing lol_audio_helper.exe")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    dist = output / "dist"
    work = output / "pyinstaller_work"
    spec = output / "pyinstaller_spec"
    common = ("--distpath", str(dist), "--workpath", str(work), "--specpath", str(spec),
              "--paths", str(APP), "--collect-all", "windows_capture",
              "--collect-all", "imageio_ffmpeg", "--collect-all", "pycaw",
              "--collect-all", "pyaudiowpatch", "--hidden-import", "yt_dlp")
    if not args.package_only:
        run("--onedir", "--windowed", "--name", "LoL_AutoCine", *common, str(APP / "app.py"))
        run("--onedir", "--windowed", "--name", "LoL_AutoCine_UI29", *common,
            "--collect-all", "webview", str(APP / "ui29_entry.py"))
        run("--onefile", "--console", "--name", "LoL_AutoCine_Capture", *common,
            str(APP / "tools" / "portable_capture_worker.py"))
    bundle = dist / "LoL_AutoCine"
    internal = bundle / "_internal"
    ui29_bundle = dist / "LoL_AutoCine_UI29"
    shutil.copy2(ui29_bundle / "LoL_AutoCine_UI29.exe", bundle / "LoL_AutoCine_UI29.exe")
    copy_tree(ui29_bundle / "_internal", internal)
    shutil.copy2(dist / "LoL_AutoCine_Capture.exe", bundle / "LoL_AutoCine_Capture.exe")
    for name in ("assets", "templates"):
        copy_tree(APP / name, internal / name)
    shutil.copy2(APP / "VERSION.txt", internal / "VERSION.txt")
    # The Codex-bundled Python runtime adds a local CA exclusion file to
    # SSLContext.__new__. Standard Python has no such file. Preserve that
    # runtime policy in frozen builds made with the bundled interpreter.
    rejected_cas = Path(ssl.__file__).with_name("codex-rejected-cas.pem")
    if rejected_cas.is_file():
        shutil.copy2(rejected_cas, internal / rejected_cas.name)
    copy_tree(APP / "design" / "ui" / "ui29_legacy", internal / "design" / "ui" / "ui29_legacy")
    flow = APP / "design" / "ui" / "ui_rethink_20261021"
    flow_bundle = internal / "design" / "ui" / "ui_rethink_20261021"
    flow_bundle.mkdir(parents=True, exist_ok=True)
    for name in ("E_main.html", "E_main_dark.html", "E_studio.html", "E_frames.html", "ui7.css"):
        shutil.copy2(flow / name, flow_bundle / name)
    copy_tree(flow / "assets", flow_bundle / "assets")
    (internal / "ui").mkdir(parents=True, exist_ok=True)
    shutil.copy2(APP / "ui" / "comparison7_screens.json", internal / "ui" / "comparison7_screens.json")
    shutil.copy2(APP / "ui" / "audit29_client.js", internal / "ui" / "audit29_client.js")
    shutil.copy2(APP / "ui" / "comparison_detail.css", internal / "ui" / "comparison_detail.css")
    (internal / "tools" / "bin").mkdir(parents=True, exist_ok=True)
    shutil.copy2(helper, internal / "tools" / "bin" / helper.name)
    fixed_info = None
    if args.webview2_fixed_folder:
        fixed = args.webview2_fixed_folder.resolve()
        if not (fixed / "msedgewebview2.exe").is_file():
            parser.error("--webview2-fixed-folder must contain msedgewebview2.exe")
        copy_tree(fixed, bundle / "WebView2Fixed")
        fixed_exe = fixed / "msedgewebview2.exe"
        fixed_info = {
            "folder": "WebView2Fixed",
            "version": fixed.name.removeprefix("Microsoft.WebView2.FixedVersionRuntime.").removesuffix(".x64"),
            "architecture": "x64",
            "msedgewebview2_sha256": hashlib.sha256(fixed_exe.read_bytes()).hexdigest(),
            "official_download_page": "https://developer.microsoft.com/en-us/microsoft-edge/webview2/",
        }
    guide = APP / "docs" / "ui_comparison7" / "TEST_GUIDE_JA.md"
    shutil.copy2(guide, bundle / "TEST_GUIDE_JA.md")
    for name in ("settings.json", "diagnostics"):
        path = internal / name
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()
    helper_hash = hashlib.sha256(helper.read_bytes()).hexdigest()
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=APP, text=True).strip()
    manifest = {"kind": "working AutoCine seven-candidate UI comparison", "layouts": list(range(1, 10)),
                "comparison_screens": 16, "comparison_groups": 7,
                "candidates": ["testB", "legacy03", "testA", "legacy06", "researchE", "legacy02", "legacy05"],
                "visual_accepted_screens": 0,
                "webview2_fixed_included": bool(args.webview2_fixed_folder),
                "webview2_fixed": fixed_info,
                "exe_smoke": "NOT_RUN_SHARED_DESKTOP" if args.skip_exe_smoke else "PASS",
                "source_commit": commit,
                "audio_helper_sha256": helper_hash,
                "note": "LoL/WGC/NVENC/audio require Windows hardware validation."}
    (bundle / "BUILD_INFO.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    (bundle / "README_TEST_JA.txt").write_text(
        "LoL AutoCine UI比較テスト版（実動作・検証用）\n"
        "LoL_AutoCine.exe は現行の配置1～9です。従来のBAT起動もこの経路です。\n"
        "LoL_AutoCine_UI29.exe はWebView2を使う7案比較版です。ブラウザ操作は不要です。\n"
        "初回起動・右端の『候補1』～『候補7』・Ctrl+Shift+U は7候補だけを表示します。\n"
        "比較画面では候補1～候補7の番号だけを表示します。\n"
        "候補3・候補6・候補7の詳細画面は原画像がないため補完と明示しています。\n"
        "外観と全操作の合格は未完了です。LoL実機検証は未完了です。\n"
        "LoL実機検証は未完了です。\n"
        + ("Microsoft WebView2 Fixed Runtime x64を同梱しています。別途Runtimeのインストールは不要です。\n"
           "Windows 10では展開先フォルダの権限要件に注意してください。Fixed Runtimeは自動更新されません。\n"
           "WebView2のMicrosoft Defender SmartScreenは、保護のため閲覧先などの情報をMicrosoftへ送信する場合があります。\n"
           "WebView2の配布条件・プライバシー: https://developer.microsoft.com/en-us/microsoft-edge/webview2/\n"
           "https://privacy.microsoft.com/privacystatement\n"
           if args.webview2_fixed_folder else
           "WindowsのMicrosoft Edge WebView2 Runtimeが必要です（このZIPには未同梱）。\n")
        + "同梱のLoL_AutoCine_Capture.exeはミラー用です。削除しないでください。\n"
        "リプレイ接続・NVENC・ゲーム音声は各PCで実機確認が必要です。\n"
        "操作順は同梱のTEST_GUIDE_JA.mdを参照してください。\n",
        encoding="utf-8")
    validate_bundle(bundle)
    # A windowed PyInstaller process can stay open on an exception dialog;
    # explicitly test import/resources with a terminating non-GUI entry path.
    if not args.skip_exe_smoke:
        subprocess.run([str(bundle / "LoL_AutoCine.exe"), "--smoke-test"],
                       cwd=bundle, timeout=30, check=True)
        subprocess.run([str(bundle / "LoL_AutoCine_UI29.exe"), "--ui29-smoke"],
                       cwd=bundle, timeout=60, check=True)
        subprocess.run([str(bundle / "LoL_AutoCine_Capture.exe"), "--help"],
                       cwd=bundle, timeout=30, check=True, stdout=subprocess.DEVNULL)
    target = output / "LoL_AutoCine_UI_Comparison_Portable.zip"
    make_zip(bundle, target)
    print(target)


if __name__ == "__main__":
    main()
