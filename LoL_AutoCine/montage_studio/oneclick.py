"""Project presets and one-click production (pure logic, no tkinter).

Design: effects-nvenc-shorts-design.md section 5 (d). The preset is a
JSON file (schema AC_MONTAGE_PROJECT_PRESET_V1) under the app's
``projects/`` folder. It stores the field values
``project_from_fields()`` needs plus the production settings
(preset / instruction / model / capture scope / encoder / output
mode / effects / callout) and the output folder.

What a preset NEVER stores: manual kills (they live in their own
``*_manual.json`` file), the BLUE/RED filming approvals and the
same-match verification result (both are re-taken every production;
step 5 of combined-dor-replay-design.md), and any secret (there is
none to store).  It DOES store the material combination
(combined / dor / replay), the dor.gg JSON paths, the target
riot id, the assist toggle and the unchecked kill ids, so loading
a preset restores the same setup -- verification still has to be
run again before a combined production can film.

One-click production loads the auto-saved ``_last.json`` (or a
selected preset), refuses loudly when an asset is missing, decides
the output path with create-only auto-numbering, and then runs the
ordinary ``Studio.start()`` flow -- including the 3D filming
confirmation dialogs. The dialogs are never skipped.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

from .direction import validate_style
from .planner import PlanError

PRESET_SCHEMA = "AC_MONTAGE_PROJECT_PRESET_V1"
PRESETS_DIRNAME = "projects"
LAST_PRESET_NAME = "_last"

# Production modes (design section 5.4): explicit in the settings
# dialog. "おまかせ" is fully automatic, "指示する" follows the
# instruction field, "部分修正" is a導線 to the revision buttons --
# it never starts a full production.
MODE_AUTO = "auto"
MODE_INSTRUCTED = "instructed"
MODE_PARTIAL = "partial"
MODES = (MODE_AUTO, MODE_INSTRUCTED, MODE_PARTIAL)
MODE_LABELS = {MODE_AUTO: "おまかせ", MODE_INSTRUCTED: "指示する",
               MODE_PARTIAL: "部分修正"}

# Preset payload shape. Field text is stored as typed (strings);
# flags are booleans; effects is {name: 0..1}. The defaults mirror
# the GUI's initial state (music_start "0", climax_align on,
# encoder "auto", output "horizontal", mode "auto").
PRESET_DEFAULTS = {
    "recording": "", "replay": "", "music": "", "reference": "",
    "events_json": "", "aliases": "",
    "match0": "", "video0": "", "match1": "", "video1": "",
    "music_start": "0", "music_duration": "",
    "clock_roi": "", "clock_start": "", "clock_end": "",
    "output_dir": "",
    "input_mode": "both", "climax_override": "",
    "encoder_policy": "auto", "output_mode": "horizontal",
    "preset": "auto", "instruction": "", "model": "",
    "capture_scope": "off", "mode": MODE_AUTO,
    # Step 4 defaults: effects おまかせ and music-section
    # auto-selection.  Saved presets keep their explicit values.
    "effects_preset": "おまかせ", "project_preset": "",
    "include_deaths": False, "auto_clock": False, "auto_sync": False,
    "same_match": False, "climax_align": True,
    "music_section_auto": True, "callout": False,
    # Multi-angle version: fix53 default ON again (Aimin
    # 2026-12-13: 3 versions); checkbox turns it off.
    # Saved presets keep their explicit values.
    "multiangle": True,
    # Replay-only version (Aimin 2026-12-12): default ON, the
    # checkbox on the main screen turns it off.
    "replayonly": True,
    "effects": {},
    # Step 5 (combined preset consistency): material combination and
    # the dor/combined setup.  material_source "" marks a legacy
    # preset saved before step 5; the GUI then infers the material
    # the old way instead of guessing a new one.
    "material_source": "", "dor_total_json": "", "dor_clip_json": "",
    "target_riot_id": "", "include_assists": False,
    "excluded_event_ids": [],
}
_ASSET_KEYS = ("recording", "replay", "music", "reference", "events_json",
               "dor_total_json", "dor_clip_json")
_ENUMS = {
    "input_mode": ("both", "recording_only", "replay_only"),
    "encoder_policy": ("auto", "nvenc", "cpu"),
    "output_mode": ("horizontal", "vertical", "both"),
    "mode": MODES,
    "preset": ("auto", "clean", "cinematic", "impact"),
    "capture_scope": ("off", "scan", "first", "all", "auto"),
    "model": ("", "qwen3-janetto-text-v2:latest", "qwen3:1.7b", "qwen3:4b"),
    "material_source": ("", "combined", "dor", "replay"),
}


def _validate_effects(value):
    """Validate a preset's effects dict via the style validator:
    unknown effect names and out-of-range strengths fail loudly."""
    if not isinstance(value, dict):
        raise ValueError("エフェクトは効果名と強さの対応表で指定してください")
    try:
        checked = validate_style({"style": "cinematic", "grade": 0.38,
                                  "accent": 0.34, "effects": value})
    except PlanError as e:
        raise ValueError(str(e)) from e
    return checked.get("effects", {})


def _validate_excluded(value):
    """Unchecked kill ids: a list of non-negative ints, de-duplicated
    in first-seen order.  Anything else fails loudly."""
    if not isinstance(value, list):
        raise ValueError("プリセットの excluded_event_ids の型が不正です")
    out = []
    for item in value:
        if type(item) is not int or item < 0:
            raise ValueError(
                "プリセットの excluded_event_ids の値が不正です")
        if item not in out:
            out.append(item)
    return out


def validate_preset_values(values):
    """Return a complete preset values dict.

    Missing fields are filled with the GUI defaults, extra fields are
    ignored (forward compatibility), and wrong types / out-of-range
    enum values fail loudly. The returned dict is a fresh copy.
    """
    if not isinstance(values, dict):
        raise ValueError("プリセットの内容が不正です")
    out = {k: (dict(v) if isinstance(v, dict)
               else list(v) if isinstance(v, list) else v)
           for k, v in PRESET_DEFAULTS.items()}
    for key, value in values.items():
        if key == "effects":
            out["effects"] = _validate_effects(value)
        elif key == "excluded_event_ids":
            out["excluded_event_ids"] = _validate_excluded(value)
        elif key in PRESET_DEFAULTS:
            if type(value) is not type(PRESET_DEFAULTS[key]):
                raise ValueError(f"プリセットの {key} の型が不正です")
            out[key] = value
        # Unknown keys are ignored: a newer preset must still load.
    for key, allowed in _ENUMS.items():
        if out[key] not in allowed:
            raise ValueError(f"プリセットの {key} の値が不正です：{out[key]}")
    # Same-match confirmation is never restored from a preset, even
    # a hand-edited one: it is re-taken for every production.
    out["same_match"] = False
    return out


def sanitize_preset_name(name):
    """File-safe preset name: no path separators, not empty, and not
    the reserved auto-save name. Returns the stripped name."""
    if not isinstance(name, str):
        raise ValueError("プリセット名は文字列で指定してください")
    name = name.strip()
    if not name:
        raise ValueError("プリセット名が空です")
    if name == LAST_PRESET_NAME:
        raise ValueError("「_last」は自動保存用の名前です")
    if name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        raise ValueError("プリセット名に使えない文字が含まれています")
    return name


def preset_path(projects_dir, name):
    """Path of a named preset file inside the projects folder."""
    if projects_dir is None or (isinstance(projects_dir,str)
                                and not projects_dir.strip()):
        raise ValueError("プリセットの保存先フォルダが空です")
    return Path(projects_dir) / (sanitize_preset_name(name) + ".json")


def list_presets(projects_dir):
    """Saved preset names (without .json), excluding the auto-saved
    _last entry. An absent folder is an empty list, not an error."""
    folder = Path(projects_dir)
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.json")
                  if p.is_file() and p.stem != LAST_PRESET_NAME)


def save_preset(path, values):
    """Write a preset file (atomic: temp file + replace). The values
    are validated first, so a bad preset never reaches the disk."""
    if path is None or (isinstance(path,str) and not path.strip()):
        raise ValueError("プリセットの保存先が空です")
    payload = {"schema": PRESET_SCHEMA,
               "values": validate_preset_values(values)}
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, allow_nan=False, indent=2)
        f.write("\n")
    os.replace(tmp, target)
    return target


def load_preset(path):
    """Read a preset file and return its validated values dict.

    A missing file raises FileNotFoundError (the caller distinguishes
    "no preset yet" from a corrupt file); a bad schema or bad values
    raises ValueError.
    """
    if path is None or (isinstance(path,str) and not path.strip()):
        raise ValueError("プリセットのパスが空です")
    target = Path(path)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise
    except OSError as e:
        raise ValueError(f"プリセットが読めません：{target}") from e
    try:
        data = json.loads(raw)
    except ValueError as e:
        raise ValueError(f"プリセットが壊れています：{target}") from e
    if not isinstance(data, dict) or data.get("schema") != PRESET_SCHEMA:
        raise ValueError(f"プリセットの形式が不正です：{target}")
    return validate_preset_values(data.get("values") or {})


def restore_values(values):
    """Apply a loaded preset: asset files that no longer exist are
    emptied and listed, so production never starts with a stale path.
    Returns (values, missing): the validated copy with missing asset
    fields set to "", and the list of missing field names. Approval
    state is never restored -- there is none in the preset.
    """
    values = validate_preset_values(values)
    missing = []
    for key in _ASSET_KEYS:
        path = values[key]
        if path and not os.path.exists(path):
            values[key] = ""
            missing.append(key)
    return values, missing


def one_click_output_path(output_dir, recording_path, output_mode="horizontal"):
    """Create-only output path for one-click production.

    ``<output_dir>/<recording stem>_montage.mp4``, auto-numbered
    ``_2``, ``_3`` ... while the file or its ``.autocine`` root
    already exists. In "both" mode the ``<stem>_shorts.mp4`` sibling
    must be free too (produce() validates it upfront). A missing
    output folder or an empty recording stem fails loudly.
    """
    if output_mode not in ("horizontal","vertical","both"):
        raise PlanError("出力モードが不正です（horizontal / vertical / both）")
    if recording_path is None or (isinstance(recording_path,str)
                                  and not recording_path.strip()):
        raise PlanError("録画ファイルが指定されていません")
    recording = Path(recording_path)
    stem = recording.stem
    if not stem:
        raise PlanError("録画ファイル名が不正です")
    directory = Path(output_dir) if output_dir else recording.parent
    if not directory.is_dir():
        raise PlanError("出力先フォルダがありません")
    number = 0
    while True:
        tag = "" if number == 0 else f"_{number + 1}"
        candidate = directory / f"{stem}_montage{tag}.mp4"
        clashes = [candidate,
                   candidate.with_name(candidate.stem + ".autocine")]
        if output_mode == "both":
            shorts = directory / f"{stem}_montage{tag}_shorts.mp4"
            clashes += [shorts, shorts.with_name(shorts.stem + ".autocine")]
        if not any(p.exists() or p.is_symlink() for p in clashes):
            return str(candidate)
        number += 1


def auto_output_path(output_dir, champion="", recording_path="",
                     output_mode="horizontal", now=None):
    """Create-only output path with an app-decided folder/file name.

    The user picks only the destination folder; the app names the
    production ``<YYYYMMDD-HHMM>_<Champion>_montage.mp4`` (champion
    omitted when unknown, recording stem as fallback), auto-numbered
    while the file, its ``.autocine`` root, or the Shorts sibling
    already exists. Never overwrites.
    """
    if output_mode not in ("horizontal","vertical","both"):
        raise PlanError("出力モードが不正です（horizontal / vertical / both）")
    directory = Path(output_dir) if output_dir else None
    if directory is None or not directory.is_dir():
        raise PlanError("保存先フォルダを選択してください")
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M")
    label = re.sub(r"[^0-9A-Za-z_\-]", "", str(champion or ""))
    if not label and recording_path:
        label = re.sub(r"[^0-9A-Za-z_\-]", "",
                       Path(recording_path).stem)[:40]
    base = f"{stamp}_{label}_montage" if label else f"{stamp}_montage"
    number = 0
    while True:
        tag = "" if number == 0 else f"_{number + 1}"
        candidate = directory / f"{base}{tag}.mp4"
        clashes = [candidate,
                   candidate.with_name(candidate.stem + ".autocine")]
        if output_mode == "both":
            shorts = directory / f"{base}{tag}_shorts.mp4"
            clashes += [shorts, shorts.with_name(shorts.stem + ".autocine")]
        if not any(q.exists() or q.is_symlink() for q in clashes):
            return str(candidate)
        number += 1

def resolve_one_click_source(projects_dir, selected_name=""):
    """Preset file one-click should load: the selected preset when one
    is named, else the auto-saved _last.json. Returns None when
    neither exists (first run: the button stays disabled)."""
    if selected_name:
        path = preset_path(projects_dir, selected_name)
        return path if path.is_file() else None
    last = Path(projects_dir) / (LAST_PRESET_NAME + ".json")
    return last if last.is_file() else None


def instruction_for_mode(mode, instruction):
    """Instruction actually used by produce(): おまかせ ignores the
    field (fully automatic); 指示する / 部分修正 use it as-is."""
    if mode not in MODES:
        raise ValueError("制作モードが不正です")
    if not isinstance(instruction,str):
        raise ValueError("制作の指示は文字列で指定してください")
    return "" if mode == MODE_AUTO else instruction


def mode_allows_production(mode):
    """(True, "") for おまかせ / 指示する. 部分修正 is a導線 to the
    revision buttons and never starts a full production."""
    if mode not in MODES:
        raise ValueError("制作モードが不正です")
    if mode == MODE_PARTIAL:
        return (False, "部分修正モードです。「部分修正」または"
                       "「手動イベントで再計画」ボタンを使ってください")
    return True, ""
