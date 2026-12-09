# -*- coding: utf-8 -*-
"""Reproducible v5.9.9 full & Codex-diff ZIPs. Run from a Git checkout.

Usage: python LoL_AutoCine/tools/package_v599.py
Prerequisite: git fetch origin codex/lol-autocine-v598-handoff
Only packages Git-tracked files; excludes personal settings, recordings and projects.
Supports both the local AutoCine repository and the GitHub handoff checkout.
"""
from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

APP = Path(__file__).resolve().parents[1]
REPO = Path(subprocess.check_output(["git", "-C", str(APP), "rev-parse", "--show-toplevel"], text=True).strip())
DIST = REPO / "dist"
PAIR_FIX = (APP / "README_v5.9.9_ChampionPairFix_JA.md").exists()
STABLE = (("integration/v5.9.9" if PAIR_FIX else "integration/v5.9.8") if REPO == APP else
          ("origin/codex/lol-autocine-v599-handoff" if PAIR_FIX else "origin/codex/lol-autocine-v598-handoff"))
EXCLUDED_DIRS = {".git", ".venv", ".pytest_cache", "__pycache__", "node_modules", "output", "outputs", "projects", "thumbnails"}
EXCLUDED_SUFFIXES = {".mp4", ".mkv", ".wav", ".avi", ".mov", ".webm", ".pyc", ".log", ".tmp"}
PACKAGE_NAME = "LoL_AutoCine_v5.9.9" + ("_ChampionPairFix" if PAIR_FIX else "")
FULL_ZIP = DIST / (PACKAGE_NAME + "_Windows_Full.zip")
DIFF_ZIP = DIST / (PACKAGE_NAME + "_Codex_MergeChanges.zip")


def run_git(*args: str) -> str:
    proc = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace", check=True)
    return proc.stdout


def in_package(path: Path) -> bool:
    rel = path.relative_to(APP)
    return (path.is_file() and
            not any(name in EXCLUDED_DIRS for name in rel.parts) and
            path.suffix.lower() not in EXCLUDED_SUFFIXES and
            rel.name != "settings.json" and
            path.resolve().is_relative_to(APP.resolve()) and
            not (len(rel.parts) > 1 and rel.parts[0] == "diagnostics"))


def write_manifest(z: ZipFile, files: list[Path]) -> None:
    for f in files:
        z.write(f, arcname="LoL_AutoCine/" + f.relative_to(APP).as_posix())


def build() -> tuple[Path, Path]:
    version = (APP / "VERSION.txt").read_text(encoding="utf-8").strip()
    if not version.startswith("5.9.9"):
        raise RuntimeError(f"VERSION.txt is not 5.9.9: {version}")
    DIST.mkdir(exist_ok=True)
    tracked = run_git("ls-files", "-z", "--", str(APP)).rstrip("\0").split("\0")
    allfiles = sorted(REPO / name for name in tracked if name and in_package(REPO / name))
    assert len(allfiles) >= 90, f"Suspiciously incomplete source: {len(allfiles)} files"
    with ZipFile(FULL_ZIP, "w", ZIP_DEFLATED, compresslevel=6) as z:
        write_manifest(z, allfiles)

    diff_names = run_git("diff", "--name-only", "-z", f"{STABLE}...HEAD", "--", str(APP)).rstrip("\0").split("\0")
    changed = [REPO / name for name in diff_names if name and in_package(REPO / name)]
    if not changed or not any(p.name == "kill_icons.py" for p in changed):
        raise RuntimeError("Expected v5.9.9 source changes are missing in the diff")
    prefix = "LoL_AutoCine/" if REPO == APP else ""
    patch = run_git("diff", "--binary", "--src-prefix=a/" + prefix,
                    "--dst-prefix=b/" + prefix, f"{STABLE}...HEAD", "--", str(APP))
    instructions = """# v5.9.9 Codex統合用差分

- 基準: `codex/lol-autocine-v598-handoff`（v5.9.8）
- 変更ファイル: このZIPに含まれる `LoL_AutoCine/` 以下
- Git推奨: 既存変更をコミットしてから差分を検査して適用する。GitHub取得用リポジトリのルートでは `git apply --check CHANGES_v5.9.9.patch` → `git apply CHANGES_v5.9.9.patch`。
- AutoCine単体のGitルート（直下にcore/やSTART.batがある構成）では `git apply --check -p2 CHANGES_v5.9.9.patch` → `git apply -p2 CHANGES_v5.9.9.patch`。
- Gitを使わない場合: 一覧を比較してから各ファイルをマージ（自動上書きは推奨しない）
- Codexが別途編集した `core/effects.py`、`core/gpu_pipeline.py`、`core/jobs.py`、`core/camera.py` 等はコンフリクト確認必須
- 音声のProcess Loopback、NVENC、TargetLock、UI設定の回帰テストを実施
- Windows/LoL/NVIDIA実機テストは配布前のLinux CIとは別に行う
"""
    if PAIR_FIX:
        instructions = instructions.replace("v5.9.9 Codex", "v5.9.9 ChampionPairFix Codex").replace(
            "codex/lol-autocine-v598-handoff`（v5.9.8）", "codex/lol-autocine-v599-handoff`（前回のv5.9.9）")
    with ZipFile(DIFF_ZIP, "w", ZIP_DEFLATED, compresslevel=6) as z:
        write_manifest(z, sorted(changed))
        z.writestr("CHANGES_v5.9.9.patch", patch)
        z.writestr("MERGE_INSTRUCTIONS_JA.md", instructions)
    for f in (FULL_ZIP, DIFF_ZIP):
        with ZipFile(f) as z:
            bad = z.testzip()
            if bad:
                raise RuntimeError(f"ZIP integrity test failed: {bad}")
            assert z.namelist(), f"{f.name} is empty"
    sums = "\n".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}"
                     for p in (FULL_ZIP, DIFF_ZIP)) + "\n"
    (DIST / "SHA256SUMS.txt").write_text(sums, encoding="utf-8")
    print(f"Full: {len(allfiles)} files, {FULL_ZIP.stat().st_size} bytes")
    print(f"Diff: {len(changed)} files, {DIFF_ZIP.stat().st_size} bytes")
    print(sums, end="")
    return FULL_ZIP, DIFF_ZIP


if __name__ == "__main__":
    build()
