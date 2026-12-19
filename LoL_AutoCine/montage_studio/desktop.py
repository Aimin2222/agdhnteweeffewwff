"""Independent Japanese preview UI; no legacy UI, Task or replay API changes."""
from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import tempfile
import threading
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from tkinter import filedialog, ttk, messagebox, simpledialog

from . import beat_this_env
from .auto_judgment import AUTO_EFFECTS_NAME, styles_for_plan
from .climax import (ClimaxState, MusicSectionState, beat_summary_text,
                     detect_file, music_auto_summary_text)
from .manual_add import build_manual_add, manual_events_path_for
from .manual_edit import (
    apply_manual_delete,
    build_manual_edit,
    build_scanner_edit,
    list_rows,
    load_manual_file,
    save_manual_file,
)
from .preview import (
    DRAFT_PREFIX,
    PreviewState,
    build_draft,
    discard_draft,
    draft_key,
    find_ffplay,
    open_with_default_player,
    play_draft,
    shot_thumbnail,
    timeline_model,
)
from .production import _fingerprints, produce, revise, revise_events
from .direction import (ADOPTED_EFFECTS, EFFECT_DEFAULTS, EffectsState,
                        revision_range)
from .oneclick import (LAST_PRESET_NAME, MODE_AUTO, MODE_INSTRUCTED,
                       MODE_LABELS, MODE_PARTIAL, MODES, PRESETS_DIRNAME,
                       instruction_for_mode, list_presets, load_preset,
                       auto_output_path, mode_allows_production, one_click_output_path,
                       preset_path, resolve_one_click_source, restore_values,
                       save_preset)
from .auto_director import (AUTO_DIRECTOR_LOG_JA,
                            apply_file_music_only_defaults)
from .capture_bridge import SCENE_STYLES
from .planner import PlanError
from .dor_flow import (
    CLIP_EVENTS_NAME as DOR_CLIP_EVENTS_NAME,
    TOTAL_EVENTS_NAME as DOR_TOTAL_EVENTS_NAME,
    DorFlow,
)
from .dor_flow import export_path as dor_export_path
from .combined_flow import (CombinedState, build_combined_export,
                            combined_export_path, combined_fingerprint,
                            compare_rosters, verify_same_match,
                            write_combined_export)
from .dor_flow import write_export as dor_write_export
from .replay_flow import (
    ReplayFlow,
    detect_current_replay,
    check_replay_prerequisites,
    fetch_players,
    launch_replay,
    list_recent_replays,
    scan_match,
    write_events_json,
)

# Effect presets (design section 3.4): named "effects" dicts. These
# live on the desktop side, not in direction.py. "既定" is the current
# output only; "キル強調" and "シネマ強め" use Trial's default
# strengths. Individual toggles override a preset (the display then
# reads "カスタム").
EFFECT_PRESETS = {
    # Step 4 initial value: per-shot effects judged from the music
    # energy / BPM / kill counts at plan time (auto_judgment.py).
    # The empty dict is a placeholder; the real per-shot effects are
    # computed from the plan, never stored here.
    AUTO_EFFECTS_NAME: {},
    "既定": {},
    # Rebuilt 2026-12-12 (lolnam/janetto analysis): one small
    # punctuation, no glitch/noise/dark vignette by default.
    "キル強調": {"flash": 0.15},
    "シネマ強め": {"glint": 0.2, "focus_blur": 0.15, "bars": 0.06},
}
EFFECT_LABELS = {
    "motion_camera": "モーションカメラ", "radial_blur": "放射ブラー",
    "zoom_blur": "ズームブラー",
    "chroma_leak": "色収差", "flash": "フラッシュ",
    "focus_blur": "フォーカスブラー", "vignette_fx": "ビネット",
    "glint": "グリント", "vr_light_leak": "光漏れ",
    "spin_motion": "スピン", "wiggle": "ウィグル",
    "film_burn": "フィルムバーン",
    "bars": "シネマバー",
}



# fix80: AIバッジ、ショット計画表示、ファイルスロット、進捗フェーズ。
# fix83: 色はfix79以前の元の色（tk/ttk既定）に戻した。機能は維持。

# 進捗メッセージ -> フェーズ表示（DeepSeek PHASE_MAPの日本語版）。
PHASE_LABELS = (
    ("音楽", "音楽を解析中"), ("ビート", "音ハメ解析中"),
    ("ローカルAI演出判断", "AI演出判断中"), ("AI", "AI演出判断中"),
    ("計画", "ショットを計画中"), ("カメラ", "カメラを解決中"),
    ("撮影", "3D撮影中"), ("録画", "録画処理中"),
    ("レンダ", "レンダリング中"), ("書き出", "書き出し中"),
    ("完了", "完了"),
)

def phase_label_for_message(message):
    """Progress string -> short phase label ('' when unknown)."""
    text = str(message or "")
    for key, label in PHASE_LABELS:
        if key in text:
            return label
    return ""

def ai_badge_state(model, available):
    """(text, state) for the header AI badge. Pure logic."""
    model = str(model or "").strip()
    if not model:
        return ("AI: なし（ルール判断）", "disabled")
    if available is None:
        return (f"AI: {model} 確認中…", "checking")
    if available:
        return (f"AI: {model} 接続OK", "ready")
    return (f"AI: {model} 未接続（ルール判断）", "not_ready")

def file_slot_filled(path):
    """True when a file-slot value is set (display only)."""
    return bool(str(path or "").strip())

def shot_plan_rows(plan):
    """Display rows for the shot-plan table from a plan dict.

    Reads plan["shots"] plus plan["auto_judgment"]["shots"]
    (tier / ai_choice). Missing judgment shows rule values, never
    invents an AI choice. Pure logic: headless-testable.
    """
    if not isinstance(plan, dict):
        return []
    judgment = plan.get("auto_judgment") or {}
    by_id = {}
    if isinstance(judgment, dict):
        for row in judgment.get("shots") or []:
            if isinstance(row, dict) and row.get("shot_id"):
                by_id[row["shot_id"]] = row
    rows = []
    for shot in plan.get("shots") or []:
        if not isinstance(shot, dict):
            continue
        row = by_id.get(shot.get("shot_id")) or {}
        ai = row.get("ai_choice") or {}
        events = [e for e in shot.get("events") or []
                  if isinstance(e, dict)]
        kills = [e for e in events if e.get("role") == "kill"]
        anchor = shot.get("anchor_output")
        start = shot.get("output_start")
        if isinstance(anchor, (int, float)) and \
                isinstance(start, (int, float)):
            kill_at = f"{(anchor - start) / 60:.1f}s"
        else:
            kill_at = "-"
        punch = ai.get("punch")
        rows.append((
            str(shot.get("shot_id") or ""),
            kill_at,
            "最終" if row.get("is_final") else "",
            str(len(kills)) if len(kills) >= 2 else "",
            str(ai.get("tier") or row.get("tier") or "(rule)"),
            str(ai.get("lut") or "(rule)"),
            f"{punch:.2f}" if isinstance(punch, (int, float))
            else "-",
            "AI" if ai else "ルール",
        ))
    return rows

class DerivedSyncCache:
    """Cache for a GUI auto-detected Sync, keyed by recording path.

    Pure logic, no tkinter: testable headlessly. Auto-detection
    (clock OCR) is heavy (up to ~180 Tesseract calls, worst 1-2 min),
    so it runs once per project and the result is reused for manual
    kill add/edit. The cache is keyed by the recording file path:
    get() returns None when the recording differs, so a stale sync is
    never applied to another file. Use clear() to discard explicitly
    (e.g. when the recording is replaced).
    """
    def __init__(self):
        self.recording = None
        self.sync = None

    def store(self, recording, sync):
        self.recording = str(recording)
        self.sync = sync

    def get(self, recording):
        if self.sync is None:
            return None
        return self.sync if self.recording == str(recording) else None

    def clear(self):
        self.recording = None
        self.sync = None


def _float_field(value, message):
    """Convert a GUI numeric field, with a user-readable error.

    Empty and non-numeric text must not leak Python's raw
    ``could not convert string to float`` message into the input
    dialog. Non-finite spellings (nan/inf) are rejected for the same
    reason: they are not usable seconds or ROI coordinates.
    """
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(message) from None
    if not math.isfinite(result):
        raise ValueError(message)
    return result


def apply_simple_sync_values(values, simple_mode, same_match_confirmed):
    """Apply the simple screen's sync defaults to start() values.

    Simple + both always uses auto-sync (clock OCR with automatic ROI
    detection); manual anchors belong to the detailed screen only.
    The same-match confirmation recorded during scanning is reused.
    Returns True when the caller still has to ask that confirmation
    before production can start. Detailed mode and the identity-sync
    input modes are left exactly as they were.
    """
    if not simple_mode or values.get("input_mode", "both") != "both":
        return False
    values["auto_sync"] = True
    values["auto_clock"] = False
    values["same_match"] = bool(same_match_confirmed)
    return not values["same_match"]


def _anchor_field_text(value):
    """Text for a sync-anchor field, without upward rounding.

    Six decimals can round a frame boundary upward (for example
    974.616666... -> 974.616667), putting video1 outside the
    recording in prepare().  Keep that concise form only when it
    round-trips exactly; otherwise use repr's round-trip precision.
    """
    text = f"{value:.6f}"
    return text if float(text) == value else repr(value)


def _anchor_fields(values):
    """Manual/dor sync anchors from GUI fields, Japanese error if bad."""
    message="同期アンカー（試合の時刻と録画の時刻の対応A/B）を秒数で入力してください"
    return {k:_float_field(values.get(k,""),message)
            for k in ("match0","video0","match1","video1")}


# fix63 場面の選び方 (scene scope): "auto" (おまかせ, the GUI
# default -- kills first, assist scenes only fill a short
# montage), "kill" (キルだけ) and "kill_assist"
# (キル＋アシスト).  Explicit kill / kill+assist choices are
# always respected; only the untouched default became auto.
SCENE_SCOPES=("auto","kill","kill_assist")
SCENE_SCOPE_STATUS={
    "auto":"現在：おまかせ（キル優先、足りなければアシスト場面を追加）",
    "kill":"現在：キルだけ",
    "kill_assist":"⚠ 現在：キル＋アシスト（アシスト場面も入ります）"}
SCENE_SCOPE_LOG={
    "auto":"場面の選び方：おまかせ（キル優先、25〜30秒に足りなければ"
           "アシスト場面を追加します）",
    "kill":"場面の選び方：キルだけ",
    "kill_assist":"場面の選び方：キル＋アシスト（アシスト場面も入ります）"}


def _scene_scope_of(values):
    """Validated scene_scope from GUI/preset values, or None.

    None means the caller never chose (legacy include_assists
    behaviour).  A present-but-invalid value fails loudly.
    """
    scope=values.get("scene_scope")
    if scope is None:
        return None
    if scope not in SCENE_SCOPES:
        raise ValueError(
            "場面の選び方は auto（おまかせ）/ kill（キルだけ）/ "
            "kill_assist（キル＋アシスト）のいずれかです")
    return scope


def _save_preset_file(path,values):
    """save_preset() plus the fix63 scene_scope.

    oneclick.validate_preset_values() ignores unknown keys
    (forward compatibility) and does not know scene_scope
    yet, so the choice is written into the saved JSON here
    and read back by _load_preset_file().  When oneclick
    learns the key, both helpers collapse to plain calls.
    """
    saved=save_preset(path,values)
    scope=values.get("scene_scope")
    if scope in SCENE_SCOPES:
        data=json.loads(Path(saved).read_text(encoding="utf-8"))
        if isinstance(data,dict) \
                and isinstance(data.get("values"),dict):
            data["values"]["scene_scope"]=scope
            tmp=Path(saved).with_name(Path(saved).name+".tmp")
            with tmp.open("w",encoding="utf-8") as f:
                json.dump(data,f,ensure_ascii=False,
                          allow_nan=False,indent=2)
                f.write("\n")
            os.replace(tmp,saved)
    return saved


def _load_preset_file(path):
    """load_preset() plus the fix63 scene_scope (see above)."""
    values=load_preset(path)
    try:
        data=json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError,ValueError):
        data=None
    scope=None
    if isinstance(data,dict) and isinstance(data.get("values"),dict):
        scope=data["values"].get("scene_scope")
    if scope in SCENE_SCOPES:
        values=dict(values)
        values["scene_scope"]=scope
    return values


def project_from_fields(values):
    """Pure UI boundary; snapshot only on the Tk main thread."""
    input_mode=values.get("input_mode","both")
    if input_mode not in ("both","recording_only","replay_only"):
        raise ValueError("制作モードが不正です")
    if input_mode=="recording_only":
        # No scanner events, no replay, no sync: the only event source
        # is the manual-events file, and the identity sync is built by
        # prepare(). Music and aliases stay required (design section 2.1).
        required=("recording","music","aliases")
        message="録画・楽曲・対象名が必要です"
    elif input_mode=="replay_only":
        required=("replay","music","aliases")
        message="リプレイ・楽曲・対象名が必要です"
    else:
        required=("recording","music","aliases") if values.get("allow_event_scan") else ("recording","music","events_json","aliases")
        message="録画・楽曲・イベントJSON・対象名が必要です"
    if any(not values.get(k,"").strip() for k in required):
        raise ValueError(message)
    # fix63: scene_scope travels into preferences so the
    # planner's auto/kill/kill_assist selection actually fires
    # from the GUI.  The legacy include_assists boolean means
    # "adopt every assist scene", so it is True only for an
    # explicit kill_assist; in auto the planner decides.
    scene_scope=_scene_scope_of(values)
    preferences={"include_deaths":bool(values.get("include_deaths",False)),
                 "include_assists":(
                     scene_scope=="kill_assist" if scene_scope
                     else bool(values.get("include_assists",False)))}
    if scene_scope:
        preferences["scene_scope"]=scene_scope
    # fix72: GUI lead in/out travel into planner preferences.
    for _k,_lo,_hi in (("lead_in_sec",0.5,5.0),
                       ("lead_out_sec",0.5,3.0)):
        try:_v=float(values.get(_k))
        except (TypeError,ValueError):continue
        preferences["pre" if _k=="lead_in_sec" else "post"]=(
            max(_lo,min(_hi,_v)))
    project={"schema":"AC_MONTAGE_PROJECT_V1",
        **{k:values.get(k,"").strip() for k in ("recording","music","events_json")},
        "player_aliases":[x.strip() for x in values["aliases"].split(",") if x.strip()],
        "music_start":float(values.get("music_start") or 0),
        "preferences":preferences,
        "input_mode":input_mode}
    if input_mode in ("recording_only","replay_only"):
        # No sync keys in either new mode: prepare() builds the identity
        # sync. Any sync checkboxes left on from another mode are
        # ignored here, never passed through.
        pass
    elif values.get("sync_source") in ("dor","combined"):
        # dor.gg JSON sync (dor-json-design.md 3.2): the anchors were
        # computed from the recording length and Full.clipEndTime by
        # dor_flow. No OCR and no same-match confirmation -- the
        # recording filename match and JSON validation are the basis.
        # sync_method records the origin instead of manual anchors.
        project["sync"]=_anchor_fields(values)
        project["sync_method"]=("COMBINED_DOR_JSON"
                                 if values.get("sync_source")=="combined"
                                 else "DOR_JSON")
    elif values.get("auto_sync"):
        if not values.get("same_match"):
            raise ValueError("同じ試合の連続録画であることを確認してください")
        project["auto_sync"]=True
    elif values.get("auto_clock"):
        if not values.get("same_match"):
            raise ValueError("同じ試合の連続録画であることを確認してください")
        roi_message="時計OCRのROIを数値で入力してください（試合時計の場所 x,y,w,h）"
        roi=[_float_field(x,roi_message)
             for x in str(values.get("clock_roi","") or "").split(",")]
        if len(roi)!=4:
            raise ValueError(roi_message)
        project["clock_ocr"]={"roi":roi,"continuous_same_match":True}
        if str(values.get("clock_start","") or "").strip():
            project["clock_ocr"]["start"]=_float_field(
                values["clock_start"],"時計の読み取り開始（録画の秒）を数値で入力してください")
        if str(values.get("clock_end","") or "").strip():
            project["clock_ocr"]["end"]=_float_field(
                values["clock_end"],"時計の読み取り終了（録画の秒）を数値で入力してください")
    else:
        project["sync"]=_anchor_fields(values)
    for key in ("replay","reference"):
        if values.get(key,"").strip():project[key]=values[key].strip()
    if values.get("music_duration","").strip():project["music_duration"]=float(values["music_duration"])
    # Climax/drop alignment (section 06). Default ON: the finale is
    # pulled towards the detected drop. The override is seconds from
    # the selected music section start (empty = automatic).
    project["climax_align"]=bool(values.get("climax_align", True))
    override=str(values.get("climax_override", "") or "").strip()
    if override:
        try:
            project["climax_override"]=float(override)
        except ValueError:
            raise ValueError("クライマックス時刻は秒数で入力してください") from None
    # Music-section auto-selection (section 06). Default OFF: only
    # pass the flag when the checkbox is on, so prepare() keeps the
    # manual section unless the user asked for auto-selection.
    if values.get("music_section_auto"):
        project["music_section_auto"]=True
    # Encoder policy (section 08). Default "auto": NVENC when a GPU is
    # available, libx264 otherwise. "nvenc" fails loudly at production
    # start when NVENC is unavailable; "cpu" never probes.
    policy=values.get("encoder_policy","auto")
    if policy not in ("auto","nvenc","cpu"):
        raise ValueError("エンコーダの指定が不正です")
    project["encoder_policy"]=policy
    # Output mode (section 08, Shorts). Default "horizontal": the
    # existing 1920x1080 output. "vertical" renders 1080x1920 only;
    # "both" renders both files (vertical gets a _shorts suffix).
    mode=values.get("output_mode","horizontal")
    if mode not in ("horizontal","vertical","both"):
        raise ValueError("出力モードが不正です")
    project["output_mode"]=mode
    # Multi-angle version (step 5 checkbox). fix59 C: combined
    # filming makes ONLY multiangle + replayonly (no normal
    # mixed version); produce() forces both on in that mode.
    # The saved values still round-trip through presets.
    multiangle=values.get("multiangle",True)
    if type(multiangle) is not bool:
        raise ValueError("複数視点版の指定が不正です")
    project["multiangle"]=multiangle
    # Replay-only version (step 5 checkbox). fix59 C: with the
    # multiangle version, one of the only two versions made;
    # it is also the primary output.
    replayonly=values.get("replayonly",True)
    if type(replayonly) is not bool:
        raise ValueError("リプレイのみ版の指定が不正です")
    project["replayonly"]=replayonly
    # HP bars (fix42): the Replay API has no per-champion bar flag,
    # so this is all champions or none.  Default ON (all).
    hp_bars=values.get("hp_bars",False)
    if type(hp_bars) is not bool:
        raise ValueError("体力バーの指定が不正です")
    project["hp_bars"]=hp_bars
    # Project preset (one-click, design section 5.2): the name of the
    # preset the values came from, recorded in the manifest only.
    # produce() never uses it; it is not fingerprinted and does not
    # affect the cache key.
    project["project_preset"]=str(values.get("project_preset","") or "")
    return project


def kill_exclude_event_ids(flow, simple_mode):
    """Event ids to exclude from the next plan.

    Only the simple screen has kill-list checkboxes, so detailed mode
    always excludes nothing. Production start and draft preview share
    this decision so their plans cannot disagree about unchecked kills.
    ``flow`` is the active simple-screen flow (ReplayFlow or DorFlow;
    both expose excluded_event_ids()).
    """
    return flow.excluded_event_ids() if simple_mode else []


def prepare_preview_plan(project, exclude_event_ids, progress=lambda s: None):
    """Prepare a draft-preview plan with the production exclusion set.

    Kept as a small headless helper: the preview worker calls this
    instead of prepare() directly, and tests can verify the resulting
    plan (including prepare()'s loud PlanError when every kill is
    unchecked) without starting tkinter.
    """
    from .project import prepare
    return prepare(project, progress=progress,
                   exclude_event_ids=list(exclude_event_ids or []))


class Studio:
    def __init__(self,root,projects_dir=None):
        self.root=root
        # Project presets (one-click, design section 5.2): JSON files
        # under <cwd>/projects/ by default. The folder is injectable
        # so tests can point it at a temp dir; the GUI never writes
        # presets anywhere else.
        self.projects_dir=Path(projects_dir) if projects_dir else Path.cwd()/PRESETS_DIRNAME
        # Production mode (design section 5.4): おまかせ / 指示する /
        # 部分修正. Default おまかせ; the instruction entry is disabled
        # while it is selected, so an instruction is never silently
        # ignored (it can only be typed in 指示する mode).
        self.mode=tk.StringVar(value=MODE_AUTO)
        self.preset_name=tk.StringVar(value="")
        self.selected_preset=tk.StringVar(value="")
        self.oneclick_status=tk.StringVar(value="")
        self.root=root
        root.title("AutoCine | Montage Studio（制作候補版）")
        root.geometry("960x820");root.minsize(780,680);root.protocol("WM_DELETE_WINDOW",self.close)
        self.messages=queue.Queue();self.running=False;self.result=None
        self.stop=threading.Event()
        self.preset=tk.StringVar(value="auto")
        self.instruction=tk.StringVar(value="")
        self.model=tk.StringVar(value="qwen3:4b")  # fix86: AI default
        self.input_mode=tk.StringVar(value="both")
        self.capture_scope=tk.StringVar(value="off")
        # The preview timeline colours planned filming ranges, so a
        # scope change makes the shown preview stale (step 2).
        self.capture_scope.trace_add(
            "write",lambda *_:self._mark_preview_stale()
            if hasattr(self,"preview_state") else None)
        self.approved_blue=tk.BooleanVar(value=False);self.approved_red=tk.BooleanVar(value=False)
        self.settings_text=tk.StringVar(value="自動演出 / 録画のみ / AIなし")
        self.fields={k:tk.StringVar(value="0" if k=="music_start" else "") for k in (
            "recording","replay","music","reference","events_json","aliases","match0","video0","match1","video1","music_start","music_duration","output","clock_roi","clock_start","clock_end")}
        self.deaths=tk.BooleanVar(value=False)
        self.auto_clock=tk.BooleanVar(value=False)
        self.same_match=tk.BooleanVar(value=False)
        self.auto_sync=tk.BooleanVar(value=False)
        self.derived_sync=DerivedSyncCache()
        self._detecting=False
        # Replay integration (simple flow): the headless ReplayFlow state
        # (ROFL / roster / selected player / scan cache / kill checks).
        # The simple/detailed toggle never touches it (design 1.6).
        self.replay_flow=ReplayFlow()
        # dor.gg JSON import (dor-json-design.md): headless DorFlow
        # state beside ReplayFlow. The main screen's material source
        # chooses which flow production uses; switching materials
        # keeps both flows' state and swaps the shared fields through
        # per-material snapshots. Step 3 makes the combined
        # recording+JSON+replay path the initial material.
        self.dor_flow=DorFlow()
        self.material_source=tk.StringVar(value="combined")
        self._material_current="combined"
        self._material_snapshots={"dor":None,"replay":None,"combined":None}
        # Combined dor+replay (combined-dor-replay-design.md step 1):
        # verification state is separate from dor-only state; it is
        # invalidated by any material/target change and never saved
        # in a preset.
        self.combined_state=CombinedState()
        self.combined_status=tk.StringVar(
            value="同じ試合の確認：まだ確認していません")
        self._combined_export_path=None
        self._dor_export_path=None
        self._dor_offset_confirmed=False
        self._dor_loading=False
        self._preset_manual_ok=False
        # Step 5: preset target/exclusion waiting for the async
        # dor reload a preset load kicked off (None = nothing).
        self._pending_preset_restore=None
        self.dor_status=tk.StringVar(value="まだ読み込んでいません")
        self.dor_scan_status=tk.StringVar(value="まだ読み込んでいません")
        self._dor_kills=[]
        # Edit mode is retained only as an internal compatibility
        # state (combined design 6.3). The user-facing screen is now
        # one main screen; detailed sections live in a fold that is
        # closed at startup. Opening the fold does not change the
        # main screen's production semantics.
        self.edit_mode=tk.StringVar(value="simple")
        self.advanced_open=tk.BooleanVar(value=False)
        self._scanning=False
        self._scan_stop=threading.Event()
        self._replay_loading=False
        self.simple_status=tk.StringVar(value="")
        self.simple_scan_status=tk.StringVar(value="まだスキャンしていません")
        # fix63: the scene-scope default is おまかせ (auto).
        # The legacy checkbox mirrors "assists are listed"
        # (auto / kill+assist), so it starts checked; toggling
        # it is an explicit kill+assist / kill-only choice.
        self.simple_include_assists=tk.BooleanVar(value=True)
        # Scene scope radio (おまかせ / キルだけ / キル＋アシスト),
        # always visible on the simple screen; kept in sync
        # with the checkbox above.
        self.simple_scene_scope=tk.StringVar(value="auto")
        # fix72 (Qwen UI): direction style + kill lead in/out.
        self.style_preset=tk.StringVar(
            value="lolnam_cinema（じゃねっとさん風）")
        self.lead_in_sec=tk.DoubleVar(value=4.0)
        self.lead_out_sec=tk.DoubleVar(value=1.5)
        self.game_rec_status=tk.StringVar(
            value="ゲーム側録画: 有効（フルスクリーン1920x1080推奨・"
                  "外部キャプチャ切替禁止）")
        # Always-visible current scene scope, so the choice is
        # obvious before production starts (never a silent
        # state inherited from a preset).
        self.simple_scene_status=tk.StringVar(
            value=SCENE_SCOPE_STATUS["auto"])
        # Assist scenes are listed (and uncheckable) from the
        # start in auto, in both material flows.
        self.replay_flow.set_scene_scope("auto")
        self.dor_flow.set_scene_scope("auto")
        self._simple_kills=[]
        self._simple_recent_paths={}
        self.sync_status=tk.StringVar(value="")
        self.manual_events=[]
        self.manual_notes={}
        self._manual_loaded_path=None
        self.kill_video_time=tk.StringVar(value="")
        self.kill_killer=tk.StringVar(value="")
        self.kill_victim=tk.StringVar(value="敵")
        self.manual_status=tk.StringVar(value="手動追加：0件")
        self.status=tk.StringVar(value="素材を登録してください")
        self.preview_state=PreviewState()
        self.preview_status=tk.StringVar(value="下書きプレビュー：未作成")
        self.preview_info=tk.StringVar(value="")
        self.climax_align=tk.BooleanVar(value=True)
        self.climax_override=tk.StringVar(value="")
        self.climax_status=tk.StringVar(value="盛り上がり：未検出")
        self.beat_status=tk.StringVar(
            value="BPM・ビート：楽曲を選ぶと自動で検出します")
        # fix47: which engine 音ハメ uses is always visible, never
        # a silent fallback.  Setup is one click (free download,
        # approved); failure keeps heuristic estimation.
        self.beat_engine_status=tk.StringVar(
            value=beat_this_env.display_text())
        self._beat_setup_running=False
        self._beat_last_used=None
        # Main-screen music summary (step 4): filled automatically
        # when a song is selected.
        self.music_auto_status=tk.StringVar(
            value="楽曲を選ぶとBPM・盛り上がりを自動で解析します")
        self._music_analyzed_path=""
        self.production_progress_value=tk.DoubleVar(value=0)
        self.production_progress_label=tk.StringVar(value="制作進捗：待機中")
        # fix80: phase line + AI badge state.
        self.phase_label=tk.StringVar(value="")
        self.ai_badge_text=tk.StringVar(value="AI: 確認中…")
        self._ai_badge_state="checking"
        self.climax_state=ClimaxState()
        self._climax_detecting=False
        self.climax_canvas=None
        self.encoder_policy=tk.StringVar(value="auto")
        self.encoder_status=tk.StringVar(value="")
        self.output_mode=tk.StringVar(value="horizontal")
        self.multiangle=tk.BooleanVar(value=True)
        self.replayonly=tk.BooleanVar(value=True)
        self.hp_bars=tk.BooleanVar(value=False)
        # Destination folder only; the production folder/file name
        # is decided by the app at start (Aimin 2026-12-11).
        self.output_dir=tk.StringVar(value="")
        # Effects (section 07). EffectsState is the headless logic
        # (preset/toggles/callout); the Tk vars below mirror it.
        # Preset values come from EFFECT_PRESETS; the per-effect
        # strength sliders step 0.05 (design section 3.6).
        self.effects_state=EffectsState(EFFECT_PRESETS)
        self.effects_preset=tk.StringVar(value=self.effects_state.preset_name)
        self.effects_on={name:tk.BooleanVar(value=False) for name in ADOPTED_EFFECTS}
        self.effects_strength={name:tk.DoubleVar(value=EFFECT_DEFAULTS[name]) for name in ADOPTED_EFFECTS}
        self.effects_callout=tk.BooleanVar(value=False)
        self._effects_applying=False
        # Music-section auto-selection (section 06). Step 4: default
        # ON -- unless the user edits the section fields by hand
        # (which turns it off, existing promise) or unchecks it, the
        # climax-containing section is chosen automatically. The
        # state object is the headless-testable logic (status text,
        # fill guard, edit-turns-off); the BooleanVar is the checkbox.
        self.music_section_auto=tk.BooleanVar(value=True)
        self.music_section_status=tk.StringVar(
            value=MusicSectionState.AUTO_STATUS)
        self.music_section_state=MusicSectionState()
        for key in ("music_start","music_duration"):
            self.fields[key].trace_add("write",self._on_music_field_edited)
        self.fields["music"].trace_add("write",self._on_music_file_changed)
        self.preview_window=None
        self.preview_timeline=None
        self.preview_thumbs={}
        self.preview_thumb_images={}
        self._preview_selected=None
        self._preview_building=False
        self._ffplay_proc=None
        self._preview_root=None
        p=ttk.Frame(root,padding=(18,12));p.pack(fill="both",expand=True)
        header=ttk.Frame(p);header.pack(fill="x")
        ttk.Label(header,text="Montage Studio",font=("Segoe UI",22,"bold")).pack(side="left")
        self._ai_badge=tk.Label(
            header,textvariable=self.ai_badge_text,cursor="hand2",
            padx=10,pady=3,highlightthickness=1)
        self._ai_badge.pack(side="right")
        self._ai_badge.bind("<Button-1>",
                            lambda _e:self.refresh_ai_badge())
        ttk.Label(p,text="Montage制作 · 1080p / 60FPS · ローカル処理").pack(anchor="w",pady=(0,8))
        beat_row=ttk.Frame(p);beat_row.pack(anchor="w",fill="x",pady=(0,8))
        ttk.Label(beat_row,textvariable=self.beat_engine_status).pack(side="left",padx=(0,8))
        self.beat_setup_btn=ttk.Button(
            beat_row,text="Beat This!を導入（無料・約200MB超）",
            command=self.start_beat_this_setup)
        self.beat_setup_btn.pack(side="left")
        self._refresh_beat_engine()
        # One-screen layout (combined design 6.1): no simple/detailed
        # screen switch. The main production flow is always visible;
        # detailed sections are folded below it and closed at startup.
        self._edit_hint=ttk.Label(
            p,text="素材を選んで対象とキルを確認し、楽曲と保存先フォルダを選んで制作します。"
            "フォルダ名とファイル名はアプリが自動で決めます。",
            wraplength=740)
        self._edit_hint.pack(anchor="w",pady=(0,4))
        # Main content scroll area: the simple steps (including step 5)
        # and detailed sections 01-08 can be taller than the window.
        # The title/edit-mode row above and the status/log below stay
        # fixed outside the scroll area, so progress and the log are
        # always visible while every production step remains reachable.
        scroll_frame=ttk.Frame(p);scroll_frame.pack(fill="both",expand=True)
        self._main_scroll_canvas=tk.Canvas(
            scroll_frame,highlightthickness=0,bd=0,bg=root.cget("bg"))
        self._main_scrollbar=ttk.Scrollbar(
            scroll_frame,orient="vertical",
            command=self._main_scroll_canvas.yview)
        self._main_scroll_canvas.configure(
            yscrollcommand=self._main_scrollbar.set)
        self._main_scroll_canvas.pack(side="left",fill="both",expand=True)
        self._main_scrollbar.pack(side="right",fill="y")
        content=ttk.Frame(self._main_scroll_canvas)
        self._main_content=content
        self._main_content_window=self._main_scroll_canvas.create_window(
            (0,0),window=content,anchor="nw")
        content.bind("<Configure>",lambda _e:self._refresh_main_scroll())
        self._main_scroll_canvas.bind(
            "<Configure>",
            lambda e:self._main_scroll_canvas.itemconfigure(
                self._main_content_window,width=e.width))
        root.bind_all("<MouseWheel>",self._on_main_mousewheel,add="+")
        root.bind_all("<Button-4>",self._on_main_mousewheel,add="+")
        root.bind_all("<Button-5>",self._on_main_mousewheel,add="+")
        preview=ttk.LabelFrame(content,text="下書きプレビュー",padding=8)
        self._preview_visible=False
        self._preview_toggle=ttk.Button(
            content,text="下書きプレビューを表示",
            command=self._toggle_preview)
        self._preview_toggle.pack(anchor="w",pady=(8,0))
        self.preview_build_btn=ttk.Button(preview,text="プレビューを作る",command=self.build_preview)
        self.preview_build_btn.grid(row=0,column=0,sticky="w",padx=(0,6))
        self.preview_open_btn=ttk.Button(preview,text="プレビューを開く",command=self.open_preview_window)
        self.preview_open_btn.grid(row=0,column=1,sticky="w",padx=(0,6))
        self.preview_play_btn=ttk.Button(preview,text="再生",command=self.play_preview,state="disabled")
        self.preview_play_btn.grid(row=0,column=2,sticky="w",padx=(0,6))
        self.preview_stop_btn=ttk.Button(preview,text="停止",command=self.stop_preview,state="disabled")
        self.preview_stop_btn.grid(row=0,column=3,sticky="w")
        ttk.Label(preview,textvariable=self.preview_status,wraplength=740).grid(row=1,column=0,columnspan=4,sticky="w",pady=(2,0))
        ttk.Label(preview,text="下書きは960×540・60fpsで、タイミングと構成の確認用です。画質の最終判断はフル書き出しで行います。"
                  "動画は別ウィンドウ（ffplay）で再生します。プレビューは録画のみで表示しています。3D撮影の切替は最終書き出しで確認してください。"
                  "プレビューはルール演出で表示しています。最終書き出しでは選択中の演出を使います。",
                  wraplength=740).grid(row=2,column=0,columnspan=4,sticky="w")
        self._status_label=ttk.Label(p,textvariable=self.status,wraplength=760)
        self._status_label.pack(anchor="w")
        # Encode progress stays outside the scroll area, so it is
        # visible on both the simple and detailed screens while a
        # production (or draft) is encoding.
        progress_row=ttk.Frame(p);progress_row.pack(fill="x",pady=(4,0))
        self._progress_row=progress_row
        self._production_progress_label=ttk.Label(
            progress_row,textvariable=self.production_progress_label)
        self._production_progress_label.pack(side="left",padx=(0,8))
        self.production_progress_bar=ttk.Progressbar(
            progress_row,maximum=100,mode="determinate",
            variable=self.production_progress_value)
        self.production_progress_bar.pack(side="left",fill="x",expand=True)
        self._phase_label_widget=ttk.Label(
            p,textvariable=self.phase_label)
        self._phase_label_widget.pack(anchor="w")
        self.log=tk.Text(p,height=7,wrap="word",state="disabled");self.log.pack(fill="x",expand=False,pady=(6,0))
        self._preview_frame=preview
        self._build_simple_frame(content)
        self._build_shot_plan_frame(content)
        self.refresh_ai_badge()
        self.toggle_input_mode()
        self._apply_edit_mode()
        root.after(150,self.poll)

    # ------------------------------------------------------------------
    # Simple / detailed edit mode (replay-integration design 1 / 6).
    # ------------------------------------------------------------------

    def _toggle_preview(self):
        # fix86: preview folded by default (simple screen).
        self._preview_visible=not self._preview_visible
        if self._preview_visible:
            self._preview_frame.pack(fill="x",pady=(8,0),
                                     after=self._preview_toggle)
            self._preview_toggle.configure(
                text="下書きプレビューを隠す")
        else:
            self._preview_frame.pack_forget()
            self._preview_toggle.configure(
                text="下書きプレビューを表示")
        self._refresh_main_scroll()

    def _is_simple_mode(self):
        return self.edit_mode.get()=="simple"

    def _apply_simple_sync(self, values):
        """Force simple+both auto-sync; ask same-match if unconfirmed.

        The dor material is exempt: its anchors come from the dor.gg
        JSON offset (or, after a preset restore, manual-equivalent
        anchors) and are decided in _apply_dor_sync -- never OCR.
        """
        if self.material_source.get() in ("dor","combined"):
            return True
        # Anchors restored from a preset are an explicit manual
        # setting, so do not replace them with auto-sync.
        if not values.get("auto_clock") \
                and not values.get("auto_sync") \
                and all(str(values.get(k,"")).strip()
                        for k in ("match0","video0","match1","video1")):
            return True
        needs_confirmation=apply_simple_sync_values(
            values,self._is_simple_mode(),
            self.replay_flow.same_match_confirmed)
        if not needs_confirmation:
            return True
        if not messagebox.askyesno(
                "同じ試合の確認",
                "録画とリプレイは同じ試合ですか？\n"
                "違う試合の組み合わせでは、同期が合わずキルと映像がずれます。"):
            return False
        self.replay_flow.same_match_confirmed=True
        values["same_match"]=True
        return True

    # ------------------------------------------------------------------
    # Material source (dor.gg JSON / ROFL) and dor sync decision
    # (dor-json-design.md 3.2 / 4.1 / 4.3).
    # ------------------------------------------------------------------

    _MATERIAL_FIELD_KEYS=("recording","events_json","aliases",
                          "match0","video0","match1","video1")

    def _material_snapshot(self):
        snap={k:self.fields[k].get() for k in self._MATERIAL_FIELD_KEYS}
        snap.update({"auto_clock":self.auto_clock.get(),
                     "auto_sync":self.auto_sync.get(),
                     "same_match":self.same_match.get()})
        return snap

    def _restore_material_snapshot(self,snap):
        if snap is None:
            for k in self._MATERIAL_FIELD_KEYS:
                self.fields[k].set("")
            self.auto_clock.set(False);self.auto_sync.set(False)
            self.same_match.set(False)
            return
        for k in self._MATERIAL_FIELD_KEYS:
            self.fields[k].set(snap[k])
        self.auto_clock.set(snap["auto_clock"])
        self.auto_sync.set(snap["auto_sync"])
        self.same_match.set(snap["same_match"])

    def _on_material_source_changed(self):
        """Material radio changed: swap shared fields, keep both flows.

        The outgoing material's shared fields (recording / events /
        aliases / anchors / sync checkboxes) are snapshotted and the
        incoming material's snapshot restored, so the detailed screen
        always shows the selected material's data (design 4.3).
        Neither flow's selection, scan/load result or kill checks are
        touched.
        """
        new=self.material_source.get()
        old=self._material_current
        if new!=old:
            self._material_snapshots[old]=self._material_snapshot()
            snap=self._material_snapshots[new]
            if snap is None and new=="combined":
                # First entry into the combined path: start from the
                # dor fields (recording/events/aliases/anchors) so the
                # user only adds the ROFL side.
                snap=self._material_snapshots.get("dor")
            self._restore_material_snapshot(snap)
            self._material_current=new
            self._preset_manual_ok=False
            self.toggle_sync_mode()
            self._mark_preview_stale()
            if self._ensure_manual_loaded():
                self.refresh_manual_list()
        self._refresh_simple_material()

    def _refresh_simple_material(self):
        """Show the step groups for the input mode + material source."""
        if getattr(self,"_simple_replay_group",None) is None:
            return
        mode=self.input_mode.get()
        material=self.material_source.get()
        both=mode=="both"
        if both:
            self._simple_material_row.grid()
        else:
            self._simple_material_row.grid_remove()
        combined_group=getattr(self,"_simple_combined_group",None)
        if mode=="recording_only":
            self._simple_replay_group.grid_remove()
            self._simple_dor_group.grid_remove()
            if combined_group is not None:combined_group.grid_remove()
            self._simple_recording_only_note.grid()
        else:
            self._simple_recording_only_note.grid_remove()
            if both and material=="combined":
                # Both sides stacked: dor group, replay group, then
                # the same-match verification group.
                self._simple_dor_group.grid(row=2)
                self._simple_replay_group.grid(row=3)
                if combined_group is not None:combined_group.grid()
            elif mode=="replay_only" or material=="replay":
                self._simple_replay_group.grid(row=2)
                self._simple_dor_group.grid_remove()
                if combined_group is not None:combined_group.grid_remove()
            else:
                self._simple_replay_group.grid_remove()
                self._simple_dor_group.grid(row=2)
                if combined_group is not None:combined_group.grid_remove()
        # Step 4: the dor recording is already chosen in step 1, so
        # only music remains; replay_only has no recording either.
        if mode=="replay_only" or (both and material in ("dor","combined")):
            self._simple_rec_row.grid_remove()
            self._simple_step4_label.configure(text="④ 楽曲を選ぶ")
        else:
            self._simple_rec_row.grid()
            self._simple_step4_label.configure(text="④ 録画と楽曲を選ぶ")
        # Step 5 dor sync basis line.
        label=self._simple_dor_sync_label
        if both and material in ("dor","combined") \
                and self.dor_flow.export is not None:
            label.configure(
                text=f"同期：dor.gg JSON（ずれ {self.dor_flow.offset:+.2f}秒）")
            if not label.winfo_manager():
                label.pack(anchor="w",pady=(2,0))
        else:
            label.pack_forget()

    def _active_kill_flow(self):
        """The flow whose kill checkboxes apply (design 4.1).

        Combined production follows the canonical event source once
        verified; before verification the dor list is provisional.
        """
        material=self.material_source.get()
        if material=="dor":
            return self.dor_flow
        if material=="combined":
            if self.combined_state.verified \
                    and self.combined_state.report.canonical=="scan":
                return self.replay_flow
            return self.dor_flow
        return self.replay_flow

    def _invalidate_combined(self, reason=None):
        """Drop any same-match verification (design 3.6)."""
        self.combined_state.clear()
        self._combined_export_path=None
        self.combined_status.set(
            "同じ試合の確認：" + (reason or "まだ確認していません"))

    def _dor_fields_match(self):
        """True while the shared fields still hold the loaded dor data."""
        flow=self.dor_flow
        if flow.export is None or self._dor_export_path is None:
            return False
        if self.fields["recording"].get().strip()!=flow.recording_path:
            return False
        events=self.fields["events_json"].get().strip()
        if events!=self._dor_export_path and not (
                self.material_source.get()=="combined"
                and self._combined_export_path
                and events==self._combined_export_path):
            return False
        anchors=self._anchors_dict()
        if anchors is None:
            return False
        return all(abs(anchors[k]-flow.anchors[k])<=0.001 for k in anchors)

    def _apply_dor_sync(self, values):
        """Decide dor sync for start()/preview values.

        Returns (state, error): state is "dor" (JSON offset anchors),
        "manual_preset" (preset-restored anchors, design 3.3), or
        None (not the dor path; existing OCR/manual logic applies).
        On "dor"/"manual_preset" the OCR flags in values are cleared
        so production can never fall back to clock OCR or an empty
        manual branch. Simple+dor without a load stops loudly instead
        of guessing a sync.
        """
        if values.get("input_mode","both")!="both":
            return None,None
        loaded=self.dor_flow.export is not None
        if self.material_source.get()=="combined":
            # Combined path (design 3.2): dor sync + replay filming.
            # Never OCR, never a silent dor-only/replay-only fallback.
            if not loaded:
                return None,("dor.ggの録画とJSONを選んでください"
                             "（①で録画を選択）")
            if not self.replay_flow.rofl_path:
                return None,("リプレイ（ROFL）を読み込んでください。"
                             "両方使う制作では録画だけへ切り替えません")
            if values.get("replay","").strip()!=self.replay_flow.rofl_path:
                return None,("リプレイ欄が読み込んだROFLと違います。"
                             "ROFLを読み込み直して、同じ試合か確認してください")
            if self._dor_fields_match() and \
                    self.fields["aliases"].get().strip()== \
                    self.dor_flow.aliases_text():
                values["sync_source"]="combined"
                values["auto_sync"]=False;values["auto_clock"]=False
                return "combined",None
            return None,("素材が変更されています。dor.gg録画とJSON、"
                         "リプレイを読み込み直して、同じ試合か確認してください")
        if self._is_simple_mode():
            if self.material_source.get()!="dor":
                return None,None
            if loaded:
                if self._dor_fields_match() and \
                        self.fields["aliases"].get().strip()== \
                        self.dor_flow.aliases_text():
                    values["sync_source"]="dor"
                    values["auto_sync"]=False;values["auto_clock"]=False
                    return "dor",None
                return None,("dor.ggの読み込み後に素材が変更されています。"
                             "①でdor.gg録画とJSONを読み込み直してください")
            if self._preset_manual_ok:
                values["auto_sync"]=False;values["auto_clock"]=False
                return "manual_preset",None
            return None,"dor.ggの録画とJSONを選んでください（①で録画を選択）"
        # Detailed: dor sync applies while the fields still hold the
        # loaded dor data and no OCR mode is selected. Hand-edited
        # anchors/events or an OCR checkbox make it manual/OCR again
        # (design 3.2); a changed recording invalidates the dor data
        # the same way, by no longer matching.
        if loaded and not values.get("auto_sync") \
                and not values.get("auto_clock") \
                and self._dor_fields_match():
            values["sync_source"]="dor"
            return "dor",None
        return None,None

    def _dor_precheck(self, state, for_preview=False):
        """Capture guard, offset confirmation, producible check.

        Returns (proceed, error). The capture guard runs before any
        filming approval dialog (design 4.3); preview films nothing,
        so it skips only that guard. Warnings are deduplicated and
        logged, never silently dropped.
        """
        if state not in ("dor","combined"):
            return True,None
        if state=="combined" and not for_preview:
            # Separate combined gate (design 3.5): verified + current
            # same-match report. Simple mode films おまかせ (auto:
            # every filmable shot, step 2); detailed uses its scope.
            scope="auto" if self._is_simple_mode() \
                else self.capture_scope.get()
            try:
                self.combined_state.ensure_capture_allowed(
                    scope,self.dor_flow,self.replay_flow)
            except PlanError as e:
                return False,str(e)
            if self.fields["events_json"].get().strip()!= \
                    self.combined_state.export_path:
                return False,("イベント欄が確認済みの両方用イベントと"
                              "違います。もう一度「同じ試合か確認」を"
                              "押してください")
        if state=="combined" and for_preview:
            events=self.fields["events_json"].get().strip()
            if self._combined_export_path \
                    and events==self._combined_export_path \
                    and not self.combined_state.is_current(
                        self.dor_flow,self.replay_flow):
                return False,("素材が変わったため、同じ試合の確認が"
                              "無効です。もう一度確認してください")
            if not self.combined_state.verified:
                self.append("注意：同じ試合の確認前なので、プレビューは"
                            "dor.ggイベントで暫定表示します")
        if state=="dor" and not for_preview:
            scope="off" if self._is_simple_mode() \
                else self.capture_scope.get()
            try:
                self.dor_flow.ensure_capture_allowed(scope)
            except PlanError as e:
                return False,str(e)
        if (self.dor_flow.needs_offset_confirmation
                or self.dor_flow.needs_filename_confirmation) \
                and not self._dor_offset_confirmed:
            reasons=[]
            if self.dor_flow.needs_filename_confirmation:
                rec_name,full_name=self.dor_flow.filename_mismatch
                reasons.append(
                    f"選んだ録画（{rec_name}）と、JSONが指す全体録画"
                    f"（{full_name}）が違います。\n"
                    "JSONは別の試合のものかもしれません。"
                    "同じフォルダで後の試合を録画すると、"
                    "dor.ggのJSONは後の試合のものに上書きされます。\n"
                    "録画ファイル名を変えただけなら進めます。")
            if self.dor_flow.needs_offset_confirmation:
                reasons.append(
                    f"録画と試合のずれが大きいです"
                    f"（{self.dor_flow.offset:+.1f}秒）。")
            if not messagebox.askyesno(
                    "同期の確認",
                    "\n".join(reasons)+"\n"
                    "同じ試合の録画とJSONですか？"
                    "違う組み合わせではキルと映像がずれます。"):
                self.status.set("制作を開始しませんでした（同期の確認でキャンセル）")
                return False,None
            self._dor_offset_confirmed=True
        if self._is_simple_mode():
            try:
                warnings=self.dor_flow.ensure_producible(
                    offset_confirmed=True,filename_confirmed=True)
            except PlanError as e:
                return False,str(e)
        else:
            warnings=list(self.dor_flow.warnings)
            outside=len(self.dor_flow.out_of_range_kills())
            if outside:
                warnings.append(
                    f"録画範囲外のキル／アシスト{outside}件は入りません")
        shown = getattr(self, "_dor_warnings_shown", None)
        if shown is None:
            shown = self._dor_warnings_shown = set()
        for warning in dict.fromkeys(warnings):
            if warning in shown:
                continue
            shown.add(warning)
            self.append(f"注意：{warning}")
        return True,None

    def _refresh_main_scroll(self):
        """Keep the scroll region and inner width matched to content."""
        canvas=getattr(self,"_main_scroll_canvas",None)
        if canvas is None:
            return
        try:
            canvas.configure(scrollregion=canvas.bbox("all"))
            width=canvas.winfo_width()
            if width>1:
                canvas.itemconfigure(self._main_content_window,width=width)
        except tk.TclError:
            pass

    # Nested widgets that consume the wheel themselves (class
    # bindings run before this bind_all handler).  Sliders are not
    # listed: Tk 8.6 Scale/TScale have no MouseWheel binding, so the
    # wheel over a slider scrolls the main content.
    _WHEEL_SCROLLER_CLASSES=("Text","Listbox","Treeview","TCombobox")

    def _nested_wheel_scroller(self, widget):
        """Nearest wheel-consuming widget at/above widget, or None.

        Returns the string "handled" for a scrollbar whose target is
        the main canvas (its class binding already scrolled it) or
        cannot be identified.
        """
        canvas=getattr(self,"_main_scroll_canvas",None)
        current=widget
        while current is not None:
            if canvas is not None and current is canvas:
                return None
            cls=current.winfo_class()
            if cls in self._WHEEL_SCROLLER_CLASSES:
                return current
            if cls in ("Scrollbar","TScrollbar"):
                if current is getattr(self,"_main_scrollbar",None):
                    return "handled"
                # A nested scrollbar (e.g. the manual-kill tree's):
                # find the scroller it belongs to among its siblings.
                master=current.master
                if master is not None:
                    for sibling in master.winfo_children():
                        if sibling.winfo_class() in (
                                "Text","Listbox","Treeview"):
                            return sibling
                return "handled"
            current=current.master
        return None

    def _wheel_scroller_can_move(self, scroller, units):
        """True if the nested widget can still move in this direction.

        Checked after the widget's class binding already ran, so a
        widget that just reached its edge reports False and the main
        canvas takes over from the same notch -- the wheel never
        feels stuck on a short kill list or a finished log.
        """
        if scroller=="handled":
            return True
        try:
            if scroller.winfo_class()=="TCombobox":
                index=scroller.current()
                values=scroller.cget("values") or ()
                if units<0:
                    return index>0
                return 0<=index<len(values)-1
            first,last=scroller.yview()
            if units<0:
                return first>1e-9
            return last<1-1e-9
        except (AttributeError,tk.TclError,TypeError,ValueError):
            return False

    def _on_main_mousewheel(self, event):
        """Scroll the main content from anywhere in the main window.

        Labels, buttons, frames, the fixed header/footer and sliders
        all scroll the main canvas.  Nested scrollers (log, kill
        lists, tree, combobox) keep priority while they can move in
        the wheel direction; at their edge the main canvas scrolls
        instead.  Other windows (preview, dialogs) are left alone.
        """
        canvas=getattr(self,"_main_scroll_canvas",None)
        if canvas is None:
            return
        if getattr(event,"num",None)==4:
            units=-1
        elif getattr(event,"num",None)==5:
            units=1
        else:
            delta=getattr(event,"delta",0) or 0
            if not delta:
                return
            # Windows reports multiples of 120; some platforms report
            # smaller deltas. One notch should still move visibly.
            units=-int(delta/120) if abs(delta)>=120 else (-1 if delta>0 else 1)
        widget=getattr(event,"widget",None)
        try:
            if widget is not None:
                if str(widget.winfo_toplevel())!=str(self.root):
                    return
                scroller=self._nested_wheel_scroller(widget)
                if scroller is not None \
                        and self._wheel_scroller_can_move(scroller,units):
                    return
        except (AttributeError,tk.TclError):
            return
        canvas.yview_scroll(units,"units")

    def _toggle_rofl_manual(self):
        """Show/hide the manual .rofl picker (fix44, collapsed)."""
        self._rofl_manual_open=not self._rofl_manual_open
        if self._rofl_manual_open:
            self._rofl_manual_row.pack(fill="x",pady=(2,0),
                                       before=self._simple_status_label)
            self._rofl_manual_btn.configure(text="手動選択を閉じる")
        else:
            self._rofl_manual_row.pack_forget()
            self._rofl_manual_btn.configure(
                text="手動で選ぶ（通常は不要）")

    def _build_scene_row(self, parent):
        """場面の選び方 row (fix44: directly under 対象を選ぶ)."""
        row=ttk.Frame(parent)
        row.pack(fill="x",pady=(4,0))
        ttk.Label(row,text="場面の選び方").pack(side="left")
        for value,label in (("auto","おまかせ（おすすめ）"),
                            ("kill","キルだけ"),
                            ("kill_assist","キル＋アシスト")):
            ttk.Radiobutton(row,text=label,
                            variable=self.simple_scene_scope,value=value,
                            command=self._on_simple_scene_scope).pack(
                                side="left",padx=(0,10))
        ttk.Label(row,textvariable=self.simple_scene_status).pack(
            side="left")
        # fix72 (Qwen UI) second row: style + lead seconds.
        row2=ttk.Frame(parent);row2.pack(fill="x",pady=(2,0))
        ttk.Label(row2,text="演出スタイル").pack(side="left")
        ttk.Combobox(row2,textvariable=self.style_preset,
                     state="readonly",width=28,
                     values=["lolnam_cinema（じゃねっとさん風）",
                             "third（標準三人称）",
                             "cinema_top（俯瞰）"]).pack(
                                 side="left",padx=(4,10))
        ttk.Label(row2,text="キル前の余裕（秒）").pack(side="left")
        ttk.Spinbox(row2,from_=1.0,to=5.0,increment=0.5,width=5,
                    textvariable=self.lead_in_sec).pack(
                        side="left",padx=(4,10))
        ttk.Label(row2,text="キル後の余裕（秒）").pack(side="left")
        ttk.Spinbox(row2,from_=0.5,to=3.0,increment=0.5,width=5,
                    textvariable=self.lead_out_sec).pack(
                        side="left",padx=(4,10))
        ttk.Label(row2,textvariable=self.game_rec_status).pack(
            side="left")
        return row


    # fix80: AI badge / file slots / shot plan display.
    def _file_slot_indicator(self,parent,var):
        """Filled/empty dot beside a file entry (display only)."""
        dot=tk.Label(parent,text="○",padx=4)
        dot.pack(side="left")
        def refresh(*_args):
            filled=file_slot_filled(var.get())
            dot.configure(text="●" if filled else "○")
        var.trace_add("write",refresh)
        refresh()
        return dot

    def _apply_ai_badge(self,model,available):
        text,state=ai_badge_state(model,available)
        self.ai_badge_text.set(text)
        self._ai_badge_state=state

    def refresh_ai_badge(self):
        """Check local Ollama in a thread; badge only, never blocks."""
        model=self.model.get().strip()
        self._apply_ai_badge(model,None if model else False)
        if not model:
            return
        def worker():
            available=False
            try:
                from .direction import _request
                entries=_request("GET","/api/tags",
                                 timeout=5).get("models")
                available=isinstance(entries,list) and any(
                    isinstance(x,dict) and x.get("name")==model
                    for x in entries)
            except Exception:
                available=False
            self.messages.put(("ai_badge",(model,available)))
        threading.Thread(target=worker,daemon=True).start()

    def _build_shot_plan_frame(self,p):
        frame=ttk.LabelFrame(
            p,text="ショット計画（AI演出判断）",padding=8)
        frame.pack(fill="x",pady=(8,0))
        self._shot_plan_frame=frame
        self._shot_plan_empty=ttk.Label(
            frame,wraplength=740,
            text="プレビューか制作をすると、ここにショットごとの"
                 "tier・LUT・パンチと、AI／ルールのどちらが"
                 "決めたかが表示されます")
        self._shot_plan_empty.pack(anchor="w")
        columns=("shot","kill","final","multi","tier","lut",
                 "punch","judge")
        tree=ttk.Treeview(frame,columns=columns,show="headings",
                          height=6)
        for col,label,width in (
                ("shot","Shot",110),("kill","キル位置",80),
                ("final","最終",60),("multi","連続キル",80),
                ("tier","Tier",90),("lut","LUT",100),
                ("punch","パンチ",80),("judge","判断",80)):
            tree.heading(col,text=label)
            tree.column(col,width=width,anchor="center")
        self._shot_plan_tree=tree

    def _show_shot_plan(self,plan):
        rows=shot_plan_rows(plan)
        tree=getattr(self,"_shot_plan_tree",None)
        if tree is None:
            return
        for item in tree.get_children():
            tree.delete(item)
        if not rows:
            tree.pack_forget()
            self._shot_plan_empty.pack(anchor="w")
            return
        self._shot_plan_empty.pack_forget()
        tree.configure(height=min(10,max(3,len(rows))))
        for row in rows:
            tree.insert("","end",values=row)
        tree.pack(fill="x")

    def _build_simple_frame(self, p):
        """Simple (かんたん) production frame: steps 1-5, click-only.

        Shares the same StringVar/BooleanVar/fields as the detailed
        sections (design 1.6): the recording/music entries, the output
        mode radio, the effect preset combo and the callout checkbox
        are the same variables the detailed screen uses. The frame's
        own layout uses grid, so hiding a step (grid_remove) never
        disturbs the order of the others.
        """
        frame=ttk.LabelFrame(p,text="Montage制作",padding=8)
        self._simple_frame=frame
        frame.columnconfigure(0,weight=1)
        mode_row=ttk.Frame(frame)
        mode_row.grid(row=0,column=0,sticky="ew")
        self._simple_mode_row=mode_row
        ttk.Label(mode_row,text="制作モード").pack(side="left")
        for value,label in (("both","両方"),("recording_only","録画のみ"),
                            ("replay_only","リプレイのみ")):
            ttk.Radiobutton(mode_row,text=label,variable=self.input_mode,
                            value=value,command=self.toggle_input_mode).pack(side="left",padx=(0,10))
        # Material source inside "both" (dor-json-design.md 4.1):
        # dor.gg recording + JSON, or ROFL replay. Both flows keep
        # their own state; only the selected material is produced.
        material_row=ttk.Frame(frame)
        material_row.grid(row=1,column=0,sticky="ew",pady=(6,0))
        self._simple_material_row=material_row
        ttk.Label(material_row,text="素材").pack(side="left")
        for value,label in (("combined","両方使う（おすすめ）"),
                            ("dor","dor.gg録画＋JSONだけ"),
                            ("replay","リプレイ（ROFL）だけ")):
            ttk.Radiobutton(material_row,text=label,
                            variable=self.material_source,value=value,
                            command=self._on_material_source_changed).pack(
                                side="left",padx=(0,10))
        # Steps 1-3 (replay): hidden as a group in recording_only mode
        # and while the dor material is selected.
        group=ttk.Frame(frame)
        group.grid(row=2,column=0,sticky="ew",pady=(8,0))
        self._simple_replay_group=group
        ttk.Label(group,text="① リプレイを読み込む").pack(anchor="w")
        row=ttk.Frame(group);row.pack(fill="x")
        ttk.Button(row,text="起動中を自動で読み取る",
                   command=self._auto_load_replay).pack(side="left",padx=(0,6))
        # fix44 (Aimin): auto-load is the normal path, so the
        # .rofl file picker is folded away; it only appears when
        # the user explicitly opens it (auto-load failure etc).
        self._rofl_manual_open=False
        self._rofl_manual_btn=ttk.Button(
            row,text="手動で選ぶ（通常は不要）",
            command=self._toggle_rofl_manual)
        self._rofl_manual_btn.pack(side="left",padx=(0,6))
        manual_row=ttk.Frame(group)
        self._rofl_manual_row=manual_row
        ttk.Button(manual_row,text="選択",
                   command=self._load_rofl_dialog).pack(
                       side="left",padx=(0,6))
        self._simple_recent=ttk.Combobox(manual_row,state="readonly",
                                         width=40)
        self._simple_recent.pack(side="left",fill="x",expand=True)
        self._simple_recent.bind("<<ComboboxSelected>>",self._on_simple_recent)
        # manual_row stays unpacked (collapsed) until toggled.
        self._simple_status_label=ttk.Label(
            group,textvariable=self.simple_status,wraplength=740)
        self._simple_status_label.pack(anchor="w")
        ttk.Label(group,text="② 対象を選ぶ").pack(anchor="w",pady=(6,0))
        self._simple_player_list=tk.Listbox(group,height=10,selectmode="browse",exportselection=False)
        self._simple_player_list.pack(fill="x")
        self._simple_player_list.bind("<<ListboxSelect>>",self._on_simple_player_selected)
        self._simple_player_note=ttk.Label(group,text="対象を1人クリックして選んでください",wraplength=740)
        self._simple_player_note.pack(anchor="w")
        self._simple_scene_row=self._build_scene_row(group)
        ttk.Label(group,text="③ キルをスキャン").pack(anchor="w",pady=(6,0))
        row=ttk.Frame(group);row.pack(fill="x")
        self._simple_scan_btn=ttk.Button(row,text="スキャン",command=self.start_scan)
        self._simple_scan_btn.pack(side="left",padx=(0,6))
        self._simple_scan_stop_btn=ttk.Button(row,text="停止",command=self._stop_scan,state="disabled")
        self._simple_scan_stop_btn.pack(side="left",padx=(0,6))
        ttk.Checkbutton(row,text="アシストも含める",variable=self.simple_include_assists,
                        command=self._on_simple_include_assists).pack(side="left")
        ttk.Label(group,textvariable=self.simple_scan_status,wraplength=740).pack(anchor="w")
        self._simple_kill_list=tk.Listbox(group,height=8,selectmode="browse",exportselection=False)
        self._simple_kill_list.pack(fill="x")
        self._simple_kill_list.bind("<Button-1>",self._on_simple_kill_click,add="+")
        # Steps 1-3 (dor.gg): recording + JSON load, target pick, kill
        # list. Shown only for both + dor material; the replay group
        # above keeps its own state meanwhile (design 4.3).
        dor_group=ttk.Frame(frame)
        dor_group.grid(row=2,column=0,sticky="ew",pady=(8,0))
        self._simple_dor_group=dor_group
        ttk.Label(dor_group,text="① dor.ggフォルダを選ぶ").pack(anchor="w")
        row=ttk.Frame(dor_group);row.pack(fill="x")
        self._dor_folder_btn=ttk.Button(row,text="dor.ggフォルダを選択",
                                        command=self._load_dor_folder_dialog)
        self._dor_folder_btn.pack(side="left",padx=(0,6))
        self._dor_pick_btn=ttk.Button(row,text="録画を選択",
                                      command=self._load_dor_dialog)
        self._dor_pick_btn.pack(side="left",padx=(0,6))
        ttk.Label(row,text="フォルダ内のJSON・クリップ・全体録画を自動で読みます。"
                  "録画だけの場合は「録画を選択」も使えます",
                  wraplength=560).pack(side="left")
        ttk.Label(dor_group,textvariable=self.dor_status,
                  wraplength=740).pack(anchor="w")
        self._dor_warnings_label=ttk.Label(dor_group,text="",wraplength=740)
        self._dor_warnings_label.pack(anchor="w")
        ttk.Label(dor_group,text="② 対象を選ぶ").pack(anchor="w",pady=(6,0))
        self._dor_player_list=tk.Listbox(dor_group,height=10,
                                         selectmode="browse",
                                         exportselection=False)
        self._dor_player_list.pack(fill="x")
        self._dor_player_list.bind("<<ListboxSelect>>",
                                   self._on_dor_player_selected)
        self._dor_player_note=ttk.Label(
            dor_group,text="録画とJSONを読み込むと、対象が自動で選ばれます",
            wraplength=740)
        self._dor_player_note.pack(anchor="w")
        self._dor_scene_row=self._build_scene_row(dor_group)
        ttk.Label(dor_group,text="③ キル一覧（チェックを外すと除外）").pack(
            anchor="w",pady=(6,0))
        row=ttk.Frame(dor_group);row.pack(fill="x")
        ttk.Checkbutton(row,text="アシストも含める",
                        variable=self.simple_include_assists,
                        command=self._on_simple_include_assists).pack(side="left")
        ttk.Label(dor_group,textvariable=self.dor_scan_status,
                  wraplength=740).pack(anchor="w")
        self._dor_kill_list=tk.Listbox(dor_group,height=8,
                                       selectmode="browse",
                                       exportselection=False)
        self._dor_kill_list.pack(fill="x")
        self._dor_kill_list.bind("<Button-1>",self._on_dor_kill_click,add="+")
        dor_group.grid_remove()
        # Same-match verification (combined path, design 3.3): shown
        # only while both sides are stacked. The button runs roster
        # comparison, then the replay scan if needed, then the full
        # kill comparison; the report summary stays visible here.
        combined_group=ttk.Frame(frame)
        combined_group.grid(row=4,column=0,sticky="ew",pady=(8,0))
        self._simple_combined_group=combined_group
        ttk.Label(combined_group,
                  text="同じ試合の確認（録画とリプレイが同じ試合か比べます）"
                  ).pack(anchor="w")
        row=ttk.Frame(combined_group);row.pack(fill="x")
        self._combined_verify_btn=ttk.Button(
            row,text="同じ試合か確認",command=self.start_combined_verify)
        self._combined_verify_btn.pack(side="left",padx=(0,6))
        ttk.Label(row,text="確認が通ると、キルの場面は録画、"
                  "その前後は3D撮影（まず1ショット）で制作できます",
                  wraplength=560).pack(side="left")
        ttk.Label(combined_group,textvariable=self.combined_status,
                  wraplength=740).pack(anchor="w")
        combined_group.grid_remove()
        # Recording-only notice (replaces steps 1-3 in that mode).
        note=ttk.Label(frame,
            text="録画のみモードでは、リプレイの読み込みとスキャンはありません。キル時刻は保存済みの手動イベントを使います。",
            wraplength=740)
        note.grid(row=4,column=0,sticky="ew",pady=(8,0))
        self._simple_recording_only_note=note
        note.grid_remove()
        # Step 4: recording + music (recording is both-mode only here;
        # music is picked in every mode -- it is required in all of them).
        step4=ttk.Frame(frame)
        step4.grid(row=5,column=0,sticky="ew",pady=(8,0))
        self._simple_step4=step4
        self._simple_step4_label=ttk.Label(step4,text="④ 録画と楽曲を選ぶ")
        self._simple_step4_label.grid(row=0,column=0,sticky="w")
        rec_row=ttk.Frame(step4)
        rec_row.grid(row=1,column=0,sticky="ew")
        self._simple_rec_row=rec_row
        ttk.Label(rec_row,text="録画").pack(side="left")
        self._slot_recording=self._file_slot_indicator(
            rec_row,self.fields["recording"])
        ttk.Entry(rec_row,textvariable=self.fields["recording"]).pack(side="left",fill="x",expand=True,padx=6)
        ttk.Button(rec_row,text="選択",command=lambda:self.pick(
            "recording",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),))).pack(side="left")
        mus_row=ttk.Frame(step4)
        mus_row.grid(row=2,column=0,sticky="ew",pady=(2,0))
        self._simple_music_row=mus_row
        ttk.Label(mus_row,text="楽曲").pack(side="left")
        self._slot_music=self._file_slot_indicator(
            mus_row,self.fields["music"])
        ttk.Entry(mus_row,textvariable=self.fields["music"]).pack(side="left",fill="x",expand=True,padx=6)
        ttk.Button(mus_row,text="選択",command=lambda:self.pick(
            "music",(("音声","*.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus *.mp4"),))).pack(side="left")
        # Step 4: automatic BPM / climax summary on the main screen.
        # Selecting a song starts the analysis in the background;
        # the result lands here and in section 06.
        self._simple_music_auto_label=ttk.Label(
            step4,textvariable=self.music_auto_status,wraplength=740)
        self._simple_music_auto_label.grid(
            row=3,column=0,sticky="w",pady=(2,0))
        # Step 5: orientation, effect preset, start / one-click / stop.
        step5=ttk.Frame(frame)
        step5.grid(row=6,column=0,sticky="ew",pady=(8,0))
        self._simple_step5=step5
        ttk.Label(step5,text="⑤ 制作する").pack(anchor="w")
        out_row=ttk.Frame(step5);out_row.pack(fill="x",pady=(2,0))
        self._simple_output_row=out_row
        ttk.Label(out_row,text="保存先フォルダ").pack(side="left")
        self._slot_output=self._file_slot_indicator(
            out_row,self.output_dir)
        self._simple_output_entry=ttk.Entry(
            out_row,textvariable=self.output_dir)
        self._simple_output_entry.pack(side="left",fill="x",expand=True,padx=6)
        self._simple_output_btn=ttk.Button(
            out_row,text="選択",command=self.pick_output)
        self._simple_output_btn.pack(side="left")
        ttk.Label(step5,
            text="フォルダ名とファイル名はアプリが日時と対象チャンピオンで自動で決めます（上書きしません）。",
            wraplength=740).pack(anchor="w",pady=(2,0))
        ori=ttk.Frame(step5);ori.pack(fill="x",pady=(4,0))
        ttk.Label(ori,text="向き").pack(side="left")
        for value,label in (("horizontal","横"),("vertical","縦"),("both","両方")):
            ttk.Radiobutton(ori,text=label,variable=self.output_mode,
                            value=value).pack(side="left",padx=(0,8))
        ttk.Checkbutton(ori,text="複数視点版も作る（テスト）",
                        variable=self.multiangle).pack(side="left",padx=(8,0))
        ttk.Checkbutton(ori,text="リプレイのみ版も作る",
                        variable=self.replayonly).pack(side="left",padx=(8,0))
        ttk.Checkbutton(ori,text="体力バーを残す（全員分）",
                        variable=self.hp_bars).pack(side="left",padx=(8,0))
        ttk.Label(step5,
            text="制作するのは複数視点版とリプレイのみ版の2本だけです"
            "（通常の混合版は作りません。主出力はリプレイのみ版です）。"
            "dor.ggフォルダと同じ試合のリプレイが必要です。",
            wraplength=740).pack(anchor="w",pady=(2,0))
        ttk.Label(step5,
            text="体力バーは対象だけ残す設定がリプレイAPIにないため、"
            "全員分残すか全員消すかのどちらかになります。",
            wraplength=740).pack(anchor="w",pady=(2,0))
        eff=ttk.Frame(step5);eff.pack(fill="x",pady=(2,0))
        ttk.Label(eff,text="エフェクト").pack(side="left")
        self._simple_effects_combo=ttk.Combobox(eff,textvariable=self.effects_preset,
            values=list(EFFECT_PRESETS)+[EffectsState.CUSTOM],state="readonly",width=14)
        self._simple_effects_combo.pack(side="left",padx=(0,8))
        self._simple_effects_combo.bind("<<ComboboxSelected>>",self._on_effects_preset)
        # fix59 B: kill text abolished -- checkbox stays visible
        # (so its absence is not a mystery) but disabled and off.
        ttk.Label(eff,text="AI演出").pack(side="left",padx=(8,0))
        self._ai_model_combo=ttk.Combobox(
            eff,textvariable=self.model,state="readonly",width=12,
            values=("", "qwen3-janetto-text-v2:latest", "qwen3:1.7b", "qwen3:4b"))
        self._ai_model_combo.pack(side="left",padx=(0,4))
        self._ai_model_combo.bind(
            "<<ComboboxSelected>>",
            lambda _e:self.refresh_ai_badge())
        ttk.Label(eff,text="（空欄=ルール判断）").pack(side="left")
        ttk.Checkbutton(eff,text="キル表示（廃止）",
                        variable=self.effects_callout,
                        command=self._on_effects_callout,
                        state="disabled").pack(side="left")
        ttk.Label(step5,
            text="エフェクト「おまかせ」は、音楽の盛り上がり・BPM・キル数から"
            "ショットごとに自動で決めます。楽曲の区間も、盛り上がりを含む"
            "区間を自動で選びます。",
            wraplength=740).pack(anchor="w",pady=(2,0))
        btns=ttk.Frame(step5);btns.pack(fill="x",pady=(6,0))
        self.simple_btn=ttk.Button(btns,text="Montage制作開始",command=self.start)
        self.simple_btn.pack(side="left",fill="x",expand=True,padx=(0,6))
        self.simple_oneclick_btn=ttk.Button(btns,text="ワンクリック制作",command=self.start_one_click)
        self.simple_oneclick_btn.pack(side="left",padx=(0,6))
        self.simple_cancel_btn=ttk.Button(btns,text="停止予約",command=self.cancel,state="disabled")
        self.simple_cancel_btn.pack(side="left")
        # fix66/68: one-click recording diagnostics (same
        # scene, recording variants 本命ddagrab外部キャプチャ+A〜D+F).
        self.recording_diag_btn=ttk.Button(
            btns,text="録画診断",command=self.start_recording_diagnostics)
        self.recording_diag_btn.pack(side="left",padx=(6,0))
        ttk.Label(step5,textvariable=self.oneclick_status,wraplength=740).pack(anchor="w",pady=(2,0))
        # dor sync basis line (design 4.2 step 5): packed only while
        # the dor material is loaded; see _refresh_simple_material.
        self._simple_dor_sync_label=ttk.Label(step5,text="",wraplength=740)
        # Auto-sync failure -> detailed manual anchors (design 5.3).
        # Packed only when an auto-sync failure is shown.
        self._simple_sync_fail_btn=ttk.Button(
            step5,text="dor.gg録画＋JSONで同期する",
            command=self._goto_manual_anchors)
        self._refresh_simple_recent()
        self._refresh_oneclick_button()

    def start_recording_diagnostics(self):
        """fix66/68: film the current scene under recording
        variants 本命ddagrab外部キャプチャ+A〜D+F once, save recording-diagnostics.json."""
        if self.running or self._replay_loading or self._scanning:
            return
        out=self.output_dir.get().strip()
        if not out:
            self.simple_status.set(
                "録画診断: 先に保存先フォルダを選んでください")
            return
        self.simple_status.set("録画診断中…（同じ場面を録画バリアント本命ddagrab外部キャプチャ+A〜D+Fで撮影）")
        def worker():
            try:
                from core.replay_api import ReplayAPI
                from . import media
                from .game_recording import run_recording_diagnostics
                _ffmpeg,_ffprobe=media.tools(prefer_nvenc=False)
                api=ReplayAPI()
                try:
                    pb=api.playback()
                    start=max(0.0,float(pb.get("time") or 0.0))
                    result=run_recording_diagnostics(
                        api,Path(out)/"recording-diagnostics",
                        start,start+6.0,
                        ffmpeg=_ffmpeg,ffprobe=_ffprobe,
                        progress=lambda m:self.messages.put(
                            ("diag_progress",m)))
                    self.messages.put(("diag_done",result))
                finally:
                    api.close()
            except Exception as e:
                self.messages.put(("diag_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def toggle_edit_mode(self):
        """Compatibility entry point; there is one screen only.

        The detailed-editing fold was removed (Aimin 2026-12-11):
        production is always the main screen with automatic
        settings, so this only re-applies the layout.
        """
        self.edit_mode.set("simple")
        self.mode.set(MODE_AUTO)
        self._apply_edit_mode()

    def _apply_edit_mode(self):
        """Repack the one-screen layout in canonical order."""
        self._preview_frame.pack_forget()
        self._simple_frame.pack_forget()
        shot_plan=getattr(self,"_shot_plan_frame",None)
        if shot_plan is not None:
            shot_plan.pack_forget()
        self._status_label.pack_forget()
        self._progress_row.pack_forget()
        phase=getattr(self,"_phase_label_widget",None)
        if phase is not None:
            phase.pack_forget()
        self.log.pack_forget()
        self._simple_frame.pack(fill="x")
        if shot_plan is not None:
            shot_plan.pack(fill="x",pady=(8,0))
        self._preview_frame.pack(fill="x",pady=(8,0))
        self._status_label.pack(anchor="w")
        self._progress_row.pack(fill="x",pady=(4,0))
        if phase is not None:
            phase.pack(anchor="w")
        self.log.pack(fill="x",expand=False,pady=(6,0))
        self._refresh_main_scroll()
        self._hide_simple_sync_fail()

    def _hide_simple_sync_fail(self):
        self._simple_sync_fail_btn.pack_forget()

    def _show_simple_sync_fail(self, reason):
        """Auto-sync failed: show the way to manual anchors."""
        self.simple_status.set(f"自動同期に失敗しました：{reason}。dor.gg録画＋JSONを使うと自動で合います")
        self._simple_sync_fail_btn.pack(anchor="w",pady=(4,0))

    def _goto_manual_anchors(self):
        """Auto-sync failed: guide to the dor.gg JSON route.

        Manual anchor entry was part of the removed detailed
        editing UI; the supported sync routes are dor.gg JSON and
        automatic clock detection.
        """
        self.sync_status.set("自動同期が失敗しました。dor.gg録画＋JSONを読み込むと自動で合います")
        self.append("自動同期が失敗しました。dor.gg録画＋JSONの読み込みを試してください")

    # ------------------------------------------------------------------
    # Replay loading / player pick / kill scan (design 2 / 3 / 4).
    # ------------------------------------------------------------------

    def _refresh_simple_recent(self):
        """Recent ROFL files for the simple frame's combobox."""
        try:
            recent=list_recent_replays()
        except Exception:
            recent=[]
        self._simple_recent_paths={p.name:p for p in recent}
        self._simple_recent["values"]=[p.name for p in recent]

    def _auto_load_replay(self):
        """Read the replay already playing in the client, if any.

        Replay API playback proves a replay is loaded; the LCU
        gameflow gameId identifies the ROFL file.  Without an id,
        the newest ROFL is loaded as the candidate and the
        same-match verification decides.  No manual pick needed.
        """
        if self.running or self._replay_loading or self._scanning:
            return
        self._replay_loading=True
        self.simple_status.set("起動中のリプレイを確認中…")
        def worker():
            try:
                found=detect_current_replay()
                if found["running"] and found["rofl_path"]:
                    rofl=Path(found["rofl_path"])
                    basis=("試合IDで特定" if found["basis"]=="lcu_game_id"
                           else "最新のリプレイ候補（同じ試合確認で裏付けます）")
                    from core.replay_api import ReplayAPI
                    api=ReplayAPI()
                    try:
                        players,warning=fetch_players(
                            api,stop=self._scan_stop)
                    finally:
                        api.close()
                    self.messages.put(("replay_auto_loaded",
                                       (players,warning,basis,str(rofl))))
                elif found["rofl_path"]:
                    self.messages.put(("replay_auto_candidate",
                                       found["rofl_path"]))
                else:
                    self.messages.put(("replay_auto_none",None))
            except Exception as e:
                self.messages.put(("replay_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def _load_rofl_dialog(self):
        if self.running or self._replay_loading or self._scanning:
            return
        try:
            from core.paths import replays_dir
            initial=str(replays_dir())
        except Exception:
            initial=""
        path=filedialog.askopenfilename(title="リプレイ（ROFL）を選択",initialdir=initial,
                                       filetypes=[("LoL Replay","*.rofl"),("すべて","*.*")])
        if path:
            self._start_rofl_load(Path(path))

    def _on_simple_recent(self, _event=None):
        name=self._simple_recent.get()
        path=self._simple_recent_paths.get(name)
        if path is not None:
            self._start_rofl_load(path)

    def _start_rofl_load(self, rofl_path):
        """Load a ROFL: launch it in the LoL client, then fetch the 10 players.

        Pre-flight warnings (design 3.5) are shown but do not block the
        launch -- the association-launch fallback can start the client
        itself. The heavy work runs in a worker thread; the result
        arrives through poll() as ("replay_players", ...) /
        ("replay_failed", ...).
        """
        if self.running or self._replay_loading or self._scanning:
            return
        for ok,message in check_replay_prerequisites():
            self.append(("✓ " if ok else "！")+message)
            if not ok:
                self.simple_status.set(message)
        self._invalidate_combined("リプレイが変わったため、確認し直してください")
        self.replay_flow.load_rofl(rofl_path)
        self.fields["replay"].set(str(rofl_path))
        self._simple_player_list.delete(0,"end")
        self._simple_player_note.configure(text="対象を1人クリックして選んでください")
        self._simple_kills=[]
        self._simple_kill_list.delete(0,"end")
        self.simple_scan_status.set("まだスキャンしていません")
        self._replay_loading=True
        self._scan_stop.clear()
        self.simple_status.set(f"リプレイを読み込み中…：{rofl_path.name}")
        def worker():
            try:
                method=launch_replay(rofl_path)
                from core.replay_api import ReplayAPI
                api=ReplayAPI()
                try:
                    players,warning=fetch_players(api,stop=self._scan_stop)
                finally:
                    api.close()
                self.messages.put(("replay_players",(players,warning,method,str(rofl_path))))
            except Exception as e:
                self.messages.put(("replay_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def _different_match_roster(self):
        """Roster report when dor + replay are provably different.

        fix39: only the combined path compares the two; a replay
        loaded on its own (replay material / replay_only) is never
        blocked by a stale dor folder.
        """
        if self.material_source.get()!="combined":
            return None
        if self.dor_flow.export is None or not self.replay_flow.players:
            return None
        roster=compare_rosters(self.dor_flow.players,
                               self.replay_flow.players)
        return None if roster.ok else roster

    def _on_simple_player_selected(self, _event=None):
        """A roster row was clicked: fix the target, auto-fill aliases (design 7.6)."""
        selection=self._simple_player_list.curselection()
        if not selection:
            return
        idx=selection[0]
        if not 0<=idx<len(self.replay_flow.players):
            return
        roster=self._different_match_roster()
        if roster is not None:
            # fix39: never overwrite the dor.gg target with a
            # player from a different match. Keep the dor target
            # (and its aliases / output name) and guide instead.
            self._simple_player_list.selection_clear(0,"end")
            if self.dor_flow.selected is not None:
                self._simple_player_note.configure(
                    text=f"対象：{self.dor_flow.selected.label()}"
                         "（dor.ggフォルダの対象を維持）")
                self.fields["aliases"].set(self.dor_flow.aliases_text())
            self.combined_status.set("同じ試合の確認："+roster.guidance())
            self.append(roster.guidance())
            messagebox.showwarning("同じ試合の確認",roster.guidance())
            return
        player=self.replay_flow.players[idx]
        aliases=self.replay_flow.select_player(player)
        if self.material_source.get()=="combined":
            self._invalidate_combined(
                "対象が変わったため、確認し直してください")
            if self._sync_combined_target("replay"):
                aliases=self.dor_flow.aliases_text()
        self.fields["aliases"].set(aliases)
        self._simple_player_note.configure(text=f"対象：{player.label()}")
        self.append(f"対象を選びました：{player.label()}")
        # A new target re-filters the cached scan (no re-scan, design 4.2).
        self._refresh_simple_kill_list()
        self._mark_preview_stale()

    def start_scan(self):
        """Scan the whole match once (design 4.2). Reuses a complete cached scan."""
        if self.running or self._scanning or self._replay_loading:
            return
        if self.replay_flow.rofl_path is None:
            messagebox.showwarning("スキャン","先にリプレイを読み込んでください")
            return
        roster=self._different_match_roster()
        if roster is not None:
            # fix39: judge from the roster before scanning, not
            # after a full 8x scan of the wrong match.
            self.combined_status.set("同じ試合の確認："+roster.guidance())
            self.append(roster.guidance())
            messagebox.showwarning("同じ試合の確認",roster.guidance())
            return
        if self.replay_flow.selected is None:
            messagebox.showwarning("スキャン","先に対象を1人選んでください")
            return
        if self.replay_flow.scan_result is not None and self.replay_flow.scan_result.complete:
            self._finish_scan(self.replay_flow.scan_result,reused=True)
            return
        if self.input_mode.get()=="both" \
                and self.material_source.get()!="combined" \
                and not self.replay_flow.same_match_confirmed:
            # One confirmation that the recording and the replay are the
            # same match (design 3.6); replay_only has no recording.
            if not messagebox.askyesno("同じ試合の確認",
                    "録画とリプレイは同じ試合ですか？\n違う試合の組み合わせでは、同期が合わずキルと映像がずれます。"):
                return
            self.replay_flow.same_match_confirmed=True
        self._scanning=True
        self._scan_stop.clear()
        # Snapshot plain state on the main thread too: the worker
        # must not observe a later ROFL switch mid-scan.
        rofl_path=self.replay_flow.rofl_path
        self._simple_scan_btn.configure(state="disabled")
        self._simple_scan_stop_btn.configure(state="normal")
        self.simple_scan_status.set("スキャン中…（リプレイを8倍速で再生しています）")
        def worker():
            try:
                from core.replay_api import ReplayAPI
                api=ReplayAPI()
                try:
                    # A complete saved scan beside the ROFL is reused
                    # instead of re-running the 8x scan (app restarts
                    # lose the in-memory cache; re-scanning crashed
                    # the client on the real machine).
                    result=scan_match(api,progress=lambda *a:self.messages.put(("scan_progress",a)),
                                      stop=self._scan_stop,
                                      rofl_path=rofl_path)
                finally:
                    api.close()
                self.messages.put(("scan_done",result))
            except Exception as e:
                self.messages.put(("scan_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def _stop_scan(self):
        if self._scanning:
            self._scan_stop.set()
            self.simple_scan_status.set("スキャンを停止しています…")
            self._simple_scan_stop_btn.configure(state="disabled")

    def _finish_scan(self, result, reused=False):
        """Cache a scan, write its export, fill the events field (design 7.4).

        In the combined path the scan export stays a separate file and
        the full same-match verification runs immediately; the events
        field only becomes the combined export when it passes.  A
        reused scan (same ROFL, already scanned) is logged as reuse,
        never as a fresh 8x scan; loading another ROFL discards the
        cache in replay_flow.load_rofl().
        """
        self.replay_flow.set_scan_result(result)
        output=self.fields["output"].get().strip()
        dest=self.replay_flow.export_path(output or None)
        written=write_events_json(result,dest)
        removed=getattr(result,"duplicates_removed",0)
        dup_note=f"（重複イベント{removed}件を除きました）" if removed else ""
        if getattr(result,"reused",False):
            self.append(f"保存済みのスキャン結果を再利用しました（再スキャンしていません）：{len(result.events)}件のイベント／{written}{dup_note}")
        elif reused:
            self.append(f"スキャン済みの試合イベントを再利用しました：{len(result.events)}件のイベント／{written}{dup_note}")
        elif getattr(result,"resumed_from",0):
            at=result.resumed_from
            self.append(f"前回の途中（{int(at//60)}分{int(at%60):02d}秒）から再開してスキャンが完了しました：{len(result.events)}件のイベント／{written}{dup_note}")
        else:
            self.append(f"スキャンが完了しました：{len(result.events)}件のイベント／{written}{dup_note}")
        if self.material_source.get()=="combined":
            self._refresh_simple_kill_list()
            self._mark_preview_stale()
            self._run_combined_verify()
            return
        self.fields["events_json"].set(str(written))
        self._refresh_simple_kill_list()
        self._mark_preview_stale()

    # ------------------------------------------------------------------
    # Combined dor+replay same-match verification (design 3.3).
    # ------------------------------------------------------------------

    def _sync_combined_target(self, source):
        """Map the selected target between dor/replay rosters.

        Returns True only when the full roster comparison passes and
        both sides now select the same person.
        """
        if self.dor_flow.export is None or not self.replay_flow.players:
            return False
        roster=compare_rosters(self.dor_flow.players,
                               self.replay_flow.players)
        if not roster.ok:
            self.combined_status.set("同じ試合の確認："+roster.summary())
            return False
        if source=="dor" and self.dor_flow.selected is not None:
            replay=roster.mapping[self.dor_flow.selected.riot_id]
            self.replay_flow.selected=replay
            self._simple_player_list.selection_clear(0,"end")
            self._simple_player_list.selection_set(
                self.replay_flow.players.index(replay))
            self._simple_player_note.configure(
                text=f"対象：{replay.label()}")
        elif source=="replay" and self.replay_flow.selected is not None:
            for dor,replay in roster.mapping.items():
                if replay is self.replay_flow.selected:
                    self.dor_flow.selected=next(
                        p for p in self.dor_flow.players
                        if p.riot_id==dor)
                    break
            if self.dor_flow.selected is not None:
                self._dor_player_list.selection_clear(0,"end")
                self._dor_player_list.selection_set(
                    self.dor_flow.players.index(self.dor_flow.selected))
                self._dor_player_note.configure(
                    text=f"対象：{self.dor_flow.selected.label()}")
        return True

    def _after_replay_players(self):
        """Roster stage of same-match verification after ROFL load."""
        if self.dor_flow.export is None:
            if self.material_source.get()=="combined":
                self.combined_status.set(
                    "同じ試合の確認：dor.gg録画とJSONも読み込んでください")
            return
        if not self.replay_flow.players:
            # Replay not loaded yet (e.g. dor loaded first): this is
            # not a roster mismatch, just the next step.
            if self.material_source.get()=="combined":
                self.combined_status.set(
                    "同じ試合の確認：リプレイ（ROFL）も読み込んでください")
            return
        roster=compare_rosters(self.dor_flow.players,
                               self.replay_flow.players)
        if not roster.ok:
            # fix39: plain guidance up front; the dor.gg target
            # stays selected and is never replaced by a player
            # from this different-match replay.
            self.replay_flow.selected=None
            self._simple_player_list.selection_clear(0,"end")
            if self.dor_flow.selected is not None:
                self._simple_player_note.configure(
                    text=f"対象：{self.dor_flow.selected.label()}"
                         "（dor.ggフォルダの対象を維持）")
            self.combined_status.set("同じ試合の確認："+roster.guidance())
            self.append(roster.guidance())
            return
        self._sync_combined_target("dor")
        self.combined_status.set(
            "同じ試合の確認：選手10人一致。"
            "「同じ試合か確認」でキルも比べます")
        self._refresh_simple_kill_list()

    def start_combined_verify(self):
        """Verify button: roster -> scan (if needed) -> kill compare."""
        if self.running or self._scanning or self._replay_loading \
                or self._dor_loading:
            return
        if self.dor_flow.export is None:
            messagebox.showwarning(
                "同じ試合の確認",
                "先にdor.gg録画とJSONを読み込んでください")
            return
        if not self.replay_flow.rofl_path or not self.replay_flow.players:
            messagebox.showwarning(
                "同じ試合の確認",
                "先にリプレイ（ROFL）を読み込んでください")
            return
        roster=compare_rosters(self.dor_flow.players,
                               self.replay_flow.players)
        if not roster.ok:
            self._invalidate_combined(roster.summary())
            self.append("同じ試合の確認："+roster.summary())
            messagebox.showwarning(
                "同じ試合の確認",
                roster.guidance()
                +"\n両方使う制作は開始しません。"
                "録画だけ／リプレイだけへは自動で切り替えません")
            return
        if self.dor_flow.selected is None \
                and self.replay_flow.selected is None:
            messagebox.showwarning(
                "同じ試合の確認","先に対象を1人選んでください")
            return
        source="dor" if self.dor_flow.selected is not None else "replay"
        self._sync_combined_target(source)
        self.fields["aliases"].set(self.dor_flow.aliases_text())
        scan=self.replay_flow.scan_result
        if scan is not None and scan.complete:
            # Same ROFL already scanned: reuse, do not re-scan at 8x.
            self._finish_scan(scan,reused=True)
        else:
            self.combined_status.set(
                "同じ試合の確認：選手10人一致。キルをスキャンしています…")
            self.start_scan()

    def _run_combined_verify(self):
        """Full kill comparison; store report + combined export."""
        try:
            report=verify_same_match(self.dor_flow,
                                     self.replay_flow.players,
                                     self.replay_flow.scan_result)
        except PlanError as e:
            self._invalidate_combined(str(e))
            self.append(f"同じ試合の確認に失敗しました：{e}")
            messagebox.showwarning("同じ試合の確認",str(e))
            return False
        if not report.ok:
            self._invalidate_combined(report.summary())
            if self._dor_export_path:
                self.fields["events_json"].set(self._dor_export_path)
            self.append("同じ試合の確認："+report.summary())
            messagebox.showwarning(
                "同じ試合の確認",
                "同じ試合として確認できませんでした。\n"
                +report.summary()
                +"\n両方使う制作は開始しません。"
                "録画だけ／リプレイだけへは自動で切り替えません")
            return False
        export=build_combined_export(self.dor_flow,
                                     self.replay_flow.scan_result,
                                     report)
        dest=combined_export_path(self.dor_flow.recording_path)
        written=write_combined_export(export,dest)
        self._combined_export_path=str(written)
        fingerprint=combined_fingerprint(self.dor_flow,self.replay_flow,
                                         str(written))
        self.combined_state.store(report,export,str(written),fingerprint)
        self.fields["events_json"].set(str(written))
        self.fields["replay"].set(str(self.replay_flow.rofl_path))
        self._transfer_combined_checks(report.canonical)
        self.combined_status.set("同じ試合の確認：OK／"+report.summary())
        self.append("同じ試合の確認：OK／"+report.summary())
        for warning in (report.events.warnings if report.events else []):
            self.append(warning)
        self._refresh_simple_kill_list()
        self._refresh_simple_material()
        return True

    def _transfer_combined_checks(self, canonical):
        """Carry unchecked kills to the canonical flow's list."""
        try:
            if canonical=="scan":
                for kill in self.dor_flow.filtered_kills():
                    if not self.dor_flow.is_checked(kill.event_id):
                        self.replay_flow.set_checked(kill.event_id,False)
            elif canonical=="dor":
                for kill in self.replay_flow.filtered_kills():
                    if not self.replay_flow.is_checked(kill.event_id):
                        self.dor_flow.set_checked(kill.event_id,False)
        except PlanError:
            pass

    def _apply_scene_scope(self,scope):
        """Apply a scene-scope choice to vars, flows and lists.

        fix63: "auto" (おまかせ) lists assist scenes in both
        flows so they can be unchecked/excluded, while the
        planner adopts them only when the kills fall short of
        the target length.  Explicit "kill" / "kill_assist"
        keep their exact old meaning.  The legacy checkbox
        mirrors "assists are listed" (auto / kill+assist).
        """
        if scope not in SCENE_SCOPES:
            scope="auto"
        self.simple_scene_scope.set(scope)
        self.simple_include_assists.set(scope!="kill")
        self.simple_scene_status.set(SCENE_SCOPE_STATUS[scope])
        self.replay_flow.set_scene_scope(scope)
        self.dor_flow.set_scene_scope(scope)
        self._refresh_simple_kill_list()
        self._mark_preview_stale()

    def _on_simple_scene_scope(self):
        self._apply_scene_scope(self.simple_scene_scope.get())

    def _on_simple_include_assists(self):
        # The legacy checkbox is an explicit choice: on =
        # キル＋アシスト (all assist scenes), off = キルだけ.
        # おまかせ is chosen with the radio above.
        self._apply_scene_scope(
            "kill_assist" if self.simple_include_assists.get()
            else "kill")

    def _refresh_simple_kill_list(self):
        """Refresh both materials' kill lists (hidden one included).

        Keeping the hidden list current means a material switch never
        shows stale rows, and each flow's checkbox state is preserved.
        """
        self._refresh_replay_kill_list()
        self._refresh_dor_kill_list()

    def _refresh_replay_kill_list(self):
        """Rebuild the simple kill list from the cached scan (design 6.2).

        Rows mirror the Trial's format (Trial _fill_kills): checkbox,
        time, role, killer -> victim, multikill. A target with 0 kills
        fails loudly with the target's name (design 4.4).
        """
        self._simple_kills=[]
        self._simple_kill_list.delete(0,"end")
        if self.replay_flow.scan_result is None:
            self.simple_scan_status.set("まだスキャンしていません")
            return
        if self.replay_flow.selected is None:
            self.simple_scan_status.set("対象を選んでからスキャンしてください")
            return
        try:
            kills=self.replay_flow.filtered_kills()
        except PlanError as e:
            self.simple_scan_status.set(str(e))
            self.append(str(e))
            return
        self._simple_kills=kills
        for k in kills:
            mark="☑" if self.replay_flow.is_checked(k.event_id) else "☐"
            multi={1:"",2:" ダブルキル",3:" トリプルキル",4:" クアドラキル"}.get(
                k.multikill," ペンタキル" if k.multikill>=5 else "")
            role="⚔ キル" if k.role=="kill" else "＋ アシスト"
            self._simple_kill_list.insert("end",
                f"{mark}  {int(k.time//60):02d}:{k.time%60:04.1f}  [{role}] {k.killer} → {k.victim}{multi}")
        assist_count=sum(1 for k in kills if k.role=="assist")
        status=f"キル {len(kills)-assist_count}件"
        if assist_count:
            status+=f"／アシスト {assist_count}件（チェックを外すと除外）"
        self.simple_scan_status.set(
            f"{status}（対象：{self.replay_flow.selected.name}）")

    def _kill_list_click(self, event, flow, listbox, kills):
        """Only a click inside the checkbox column toggles it.

        Shared by the replay and dor kill lists (Trial
        _on_kill_list_click); each flow keeps its own checkbox state.
        """
        if not kills:
            return
        idx=listbox.nearest(event.y)
        if not 0<=idx<len(kills):
            return
        bbox=listbox.bbox(idx)
        if not bbox or not (bbox[1]<=event.y<=bbox[1]+bbox[3]):
            return
        import tkinter.font as tkfont
        width=tkfont.Font(font=listbox.cget("font")).measure("☑")+13
        if event.x<0 or event.x>width:
            return
        kill=kills[idx]
        flow.set_checked(kill.event_id,not flow.is_checked(kill.event_id))
        self._refresh_simple_kill_list()
        self._mark_preview_stale()
        return "break"

    def _on_simple_kill_click(self, event):
        return self._kill_list_click(event,self.replay_flow,
                                     self._simple_kill_list,
                                     self._simple_kills)

    def _on_dor_kill_click(self, event):
        return self._kill_list_click(event,self.dor_flow,
                                     self._dor_kill_list,self._dor_kills)

    # ------------------------------------------------------------------
    # dor.gg recording + JSON loading (dor-json-design.md 4.2 / 4.3).
    # ------------------------------------------------------------------

    def _load_dor_folder_dialog(self):
        """Pick the dor.gg match folder (clip mode entry point)."""
        if self.running or self._dor_loading or self._scanning \
                or self._replay_loading:
            return
        path=filedialog.askdirectory(title="dor.ggの試合フォルダを選択")
        if not path:
            return
        self._start_dor_folder_load(Path(path))

    def _start_dor_folder_load(self, folder):
        if self.running or self._dor_loading:
            return
        self._dor_loading=True
        self.dor_status.set(f"dor.ggフォルダを読み込み中…：{folder.name}")
        scene_scope=self.simple_scene_scope.get()
        def worker():
            try:
                flow=DorFlow()
                flow.set_scene_scope(scene_scope)
                flow.load_folder(
                    folder,
                    lambda p: self._probe_recording_duration(p))
                written=dor_write_export(
                    flow.export, dor_export_path(flow.recording_path))
                self.messages.put(("dor_loaded",(flow,str(written))))
            except Exception as e:
                self.messages.put(("dor_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def _load_dor_dialog(self):
        """Pick the full recording; JSONs auto-detect beside it.

        When TotalEvents.json / ClipEvents.json are not beside the
        recording, each missing file is picked individually. Cancelling
        either pick aborts the load with the reason shown -- the load
        never guesses a JSON from elsewhere.
        """
        if self.running or self._dor_loading or self._scanning \
                or self._replay_loading:
            return
        path=filedialog.askopenfilename(
            title="dor.ggの全体録画を選択",
            filetypes=[("動画","*.mp4 *.mkv *.mov *.avi *.webm"),
                       ("すべて","*.*")])
        if not path:
            return
        recording=Path(path)
        picked={}
        for key,name in (("total",DOR_TOTAL_EVENTS_NAME),
                         ("clip",DOR_CLIP_EVENTS_NAME)):
            candidate=recording.with_name(name)
            if candidate.is_file():
                picked[key]=candidate
                continue
            chosen=filedialog.askopenfilename(
                title=f"{name} を選択",initialdir=str(recording.parent),
                filetypes=[("JSON","*.json"),("すべて","*.*")])
            if not chosen:
                msg=(f"{name} が見つかりません。録画と同じフォルダに"
                     "TotalEvents.json と ClipEvents.json があるか"
                     "確認してください")
                self.dor_status.set(msg)
                self.append(msg)
                return
            picked[key]=Path(chosen)
        self._start_dor_load(recording,picked["total"],picked["clip"])

    @staticmethod
    def _probe_recording_duration(recording):
        """Recording length via ffprobe, same definition as prepare().

        media.duration(info, "video") -- the offset must use exactly
        the duration prepare() will use, or a definition difference
        becomes a systematic sync error (design 1.5).
        """
        from . import media
        from .project import VIDEO
        try:
            _ffmpeg,ffprobe=media.tools(prefer_nvenc=False)
            video=media.local_file(str(recording),VIDEO)
            info=media.probe(video,ffprobe)
            return media.duration(info,"video")
        except Exception as e:
            raise PlanError(
                f"録画の長さを確認できませんでした：{e}") from e

    def _start_dor_load(self, recording, total_path, clip_path,
                        duration=None):
        """Load dor recording + JSON in a worker (ffprobe + parse).

        A fresh DorFlow is built off-thread and swapped in only on
        success, so a failed load leaves the previous state untouched.
        ``duration`` is injectable for tests; normally ffprobe fills it.
        """
        if self.running or self._dor_loading:
            return
        recording=Path(recording)
        self._dor_loading=True
        self.dor_status.set(f"dor.gg録画とJSONを読み込み中…：{recording.name}")
        # Snapshot Tk state on the main thread: worker threads must
        # never read Tk variables.
        scene_scope=self.simple_scene_scope.get()
        def worker():
            try:
                flow=DorFlow()
                flow.set_scene_scope(scene_scope)
                dur=duration if duration is not None else \
                    self._probe_recording_duration(recording)
                flow.load(recording,total_path,clip_path,dur)
                written=dor_write_export(flow.export,
                                         dor_export_path(recording))
                self.messages.put(("dor_loaded",(flow,str(written))))
            except Exception as e:
                self.messages.put(("dor_failed",str(e)))
        threading.Thread(target=worker,daemon=True).start()

    def _finish_dor_load(self, flow, export_path):
        """Adopt a loaded DorFlow: fill shared fields, show roster/kills."""
        self.dor_flow=flow
        self._invalidate_combined(
            "dor.gg素材が変わったため、確認し直してください")
        self._dor_export_path=str(export_path)
        self._dor_offset_confirmed=False
        self._preset_manual_ok=False
        # Loading dor data makes dor the active material, unless the
        # combined path is selected (then it stays combined and the
        # replay side is kept). The outgoing material's fields are
        # snapshotted first (design 4.3).
        if self._material_current not in ("dor","combined"):
            self._material_snapshots[self._material_current]= \
                self._material_snapshot()
            self._material_current="dor"
            self.material_source.set("dor")
        if self.input_mode.get()!="both":
            self.input_mode.set("both")
        self.fields["recording"].set(flow.recording_path)
        self.fields["events_json"].set(str(export_path))
        self.fields["aliases"].set(flow.aliases_text())
        for k in ("match0","video0","match1","video1"):
            self.fields[k].set(_anchor_field_text(flow.anchors[k]))
        self.auto_clock.set(False);self.auto_sync.set(False)
        self.same_match.set(False)
        self.derived_sync.clear()
        self.sync_status.set(
            f"同期：dor.gg JSON（ずれ {flow.offset:+.2f}秒、連続録画として計算）")
        self._dor_player_list.delete(0,"end")
        for player in flow.players:
            self._dor_player_list.insert("end",player.label())
        if flow.selected is not None:
            self._dor_player_list.selection_set(
                flow.players.index(flow.selected))
            note=f"対象：{flow.selected.label()}"
            if flow.auto_selected:
                note+="（自動選択）"
            self._dor_player_note.configure(text=note)
        else:
            self._dor_player_note.configure(
                text="対象を1人クリックして選んでください")
        minutes,seconds=divmod(int(flow.game_length or 0),60)
        status=(f"{flow.status}／試合{minutes}分{seconds:02d}秒")
        self.dor_status.set(status)
        self.append(status)
        warnings=list(dict.fromkeys(flow.warnings))
        self._dor_warnings_label.configure(
            text="\n".join(f"注意：{w}" for w in warnings))
        self._dor_warnings_shown = set(warnings)
        for warning in warnings:
            self.append(f"注意：{warning}")
        if self._pending_preset_restore is not None:
            pending=self._pending_preset_restore
            self._pending_preset_restore=None
            self._apply_preset_target_and_exclusions(pending)
            self.append(
                "プリセットの対象とキル除外を復元しました。"
                "同じ試合の確認はやり直してください")
        self.toggle_input_mode()
        self._refresh_dor_kill_list()
        if self.material_source.get()=="combined":
            self._after_replay_players()
            # Folder-first flow: do not make the user pick the
            # replay by hand -- read the one already playing, or
            # fall back to the newest ROFL candidate.
            if flow.folder_path and not self.replay_flow.players \
                    and not self._replay_loading:
                self._auto_load_replay()
        self._mark_preview_stale()
        if self._ensure_manual_loaded():
            self.refresh_manual_list()

    def _on_dor_player_selected(self, _event=None):
        """A dor roster row was clicked: fix target, auto-fill aliases."""
        selection=self._dor_player_list.curselection()
        if not selection:
            return
        idx=selection[0]
        if not 0<=idx<len(self.dor_flow.players):
            return
        player=self.dor_flow.players[idx]
        aliases=self.dor_flow.select_player(player)
        if self.material_source.get()=="combined":
            self._invalidate_combined(
                "対象が変わったため、確認し直してください")
            self._sync_combined_target("dor")
        self.fields["aliases"].set(aliases)
        self._dor_player_note.configure(text=f"対象：{player.label()}")
        self.append(f"対象を選びました：{player.label()}")
        self._refresh_dor_kill_list()
        self._mark_preview_stale()

    def _refresh_dor_kill_list(self):
        """Rebuild the dor kill list from the loaded JSON events.

        Same row format as the replay list; kills outside the
        recording range stay visible, marked 録画範囲外, because
        checking them cannot put them into the plan (design 4.2).
        """
        if getattr(self,"_dor_kill_list",None) is None:
            return
        self._dor_kills=[]
        self._dor_kill_list.delete(0,"end")
        flow=self.dor_flow
        if flow.export is None:
            self.dor_scan_status.set("まだ読み込んでいません")
            return
        if flow.selected is None:
            self.dor_scan_status.set("対象を選んでください")
            return
        try:
            kills=flow.filtered_kills()
        except PlanError as e:
            self.dor_scan_status.set(str(e))
            self.append(str(e))
            return
        self._dor_kills=kills
        outside=0
        for k in kills:
            mark="☑" if flow.is_checked(k.event_id) else "☐"
            multi={1:"",2:" ダブルキル",3:" トリプルキル",
                   4:" クアドラキル"}.get(
                       k.multikill," ペンタキル" if k.multikill>=5 else "")
            role="⚔ キル" if k.role=="kill" else "＋ アシスト"
            suffix=""
            _state,label=(flow.clip_status(k.event_id)
                          if flow.folder_path else (None,""))
            if label:
                suffix=f"（{label}）"
                if _state=="no_material":
                    outside+=1
            elif not flow.is_in_recording_range(k):
                suffix="（録画範囲外）"
                outside+=1
            self._dor_kill_list.insert(
                "end",
                f"{mark}  {int(k.time//60):02d}:{k.time%60:04.1f}  "
                f"[{role}] {k.killer} → {k.victim}{multi}{suffix}")
        assist_count=sum(1 for k in kills if k.role=="assist")
        status=f"キル {len(kills)-assist_count}件"
        if assist_count:
            status+=(f"／アシスト {assist_count}件"
                     "（チェックを外すと除外）")
        status+=f"（対象：{flow.selected.name}）"
        if outside:
            status+=f"／素材なし・録画範囲外 {outside}件は入りません"
        self.dor_scan_status.set(status)

    def _on_auto_clock(self):
        if self.auto_clock.get():
            self.auto_sync.set(False)
            self._note_dor_sync_replaced()
        self.toggle_sync_mode()

    def _on_auto_sync(self):
        if self.auto_sync.get():
            self.auto_clock.set(False)
            self._note_dor_sync_replaced()
        self.toggle_sync_mode()

    def _note_dor_sync_replaced(self):
        """OCR selected over a loaded dor sync: say so (design 3.2)."""
        if self.dor_flow.export is not None and self._dor_fields_match():
            self.sync_status.set(
                "自動同期を選択しました（dor.gg JSONの同期は使いません）")

    def toggle_input_mode(self):
        """Refresh the main screen for the selected production mode."""
        mode=self.input_mode.get()
        if mode=="recording_only":
            self.manual_status.set("録画のみモード：キル時刻は保存済みの手動イベントを使います")
        elif mode=="replay_only":
            self.manual_status.set("リプレイモード：録画が無いため、映像は3D撮影で作ります")
        else:
            self.manual_status.set(
                f"スキャンしたキルは自動で入ります。手動追加：{len(self.manual_events)}件")
        self._refresh_simple_material()

    def toggle_sync_mode(self):
        """Sync controls were removed with detailed editing.

        Sync is automatic (dor.gg JSON offset or clock detection);
        the state variables keep their defaults.
        """
        return

    def _detect_sync_sync(self, progress=lambda s: None,
                          recording=None, same_match=None):
        """Detect the sync by auto clock-OCR (synchronous core).

        Returns (sync, error): sync is a planner.Sync, or None when
        detection failed (error is the Japanese reason). Uses the
        cached derived_sync when it belongs to the current recording;
        otherwise runs read_clock_sync_auto() once and caches it.
        progress is a plain callback (no tkinter use here) so the
        caller can show progress on its own thread.

        ``recording`` / ``same_match`` are main-thread snapshots of
        the Tk variables: worker-thread callers MUST pass them (a
        worker must never read Tk vars).  The None defaults read the
        vars directly and are only for synchronous main-thread
        callers (_manual_anchors).
        """
        from . import media
        from .project import VIDEO
        from .sync_ocr import read_clock_sync_auto
        if recording is None:
            recording = self.fields["recording"].get()
        recording = recording.strip()
        if not recording:
            return None, "録画を登録してください"
        cached = self.derived_sync.get(recording)
        if cached is not None:
            return cached, None
        if same_match is None:
            same_match = self.same_match.get()
        if not same_match:
            return None, "同じ試合の連続録画であることを確認してください"
        try:
            ffmpeg, _ffprobe = media.tools(prefer_nvenc=False)
            video = media.local_file(recording, VIDEO)
            source_info = media.probe(video, _ffprobe)
            sync, _report = read_clock_sync_auto(
                video, source_info, {"continuous_same_match": True},
                ffmpeg, progress)
        except Exception as e:
            return None, str(e)
        self.derived_sync.store(recording, sync)
        return sync, None

    def _show_derived_sync(self, sync):
        """Display a detected Sync (read-only anchors) in the status line."""
        self.sync_status.set(
            f"自動同期を検出しました：試合 {sync.match0:.3f}秒＝録画 {sync.video0:.3f}秒、"
            f"試合 {sync.match1:.3f}秒＝録画 {sync.video1:.3f}秒")
        self.append(f"自動同期を検出しました：{sync}")

    def detect_sync(self):
        """Run auto clock-OCR sync detection in a background thread.

        The result (Sync or a clear failure reason) arrives through
        poll() as ("sync_detected", ...) / ("sync_failed", ...), so
        the GUI stays responsive during the heavy OCR work (up to
        ~180 Tesseract calls, worst 1-2 min). Detection runs once per
        project; the result is cached in derived_sync.
        """
        if self.running or self._detecting:
            return
        recording = self.fields["recording"].get().strip()
        if not recording:
            messagebox.showwarning("自動同期", "録画を登録してください")
            return
        if not self.same_match.get():
            messagebox.showwarning("自動同期", "同じ試合の連続録画であることを確認してください")
            return
        cached = self.derived_sync.get(recording)
        if cached is not None:
            self._show_derived_sync(cached)
            return
        self._detecting = True
        self.sync_status.set("時刻合わせを自動検出中…（録画画面の試合時計を読み取っています。最大1〜2分かかります）")
        # Snapshot Tk state on the main thread for the worker.
        same_match = self.same_match.get()

        def worker():
            try:
                sync, error = self._detect_sync_sync(
                    lambda s: self.messages.put(("progress", s)),
                    recording=recording, same_match=same_match)
                if error is not None:
                    self.messages.put(("sync_failed", error))
                else:
                    self.messages.put(("sync_detected", sync))
            except Exception as e:
                self.messages.put(("sync_failed", str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def detect_climax(self, auto=False):
        """Run climax/BPM/beat detection on the whole music file.

        Decodes the file once (up to 900s); the same analysis gives
        the energy curve, BPM, beat positions and tempo map. Results
        are display-only (main screen summary + section 06) and do
        not change the plan until production runs. Runs in a worker
        thread so the GUI stays responsive during the decode.

        Step 4: selecting a song calls this with auto=True.  Auto
        analysis never pops a dialog: an empty field is ignored and
        a failure is shown in the status lines / log only.  The
        section-06 button (auto=False) keeps the warning dialog.
        Returns True when an analysis was started.
        """
        if self.running or self._climax_detecting:
            return False
        music = self.fields["music"].get().strip()
        if not music:
            if not auto:
                messagebox.showwarning("盛り上がり・BPM",
                                       "楽曲を登録してください")
            return False
        self._climax_detecting = True
        self.climax_status.set("盛り上がりを検出中…（楽曲をデコードしています）")
        self.beat_status.set("BPM・ビートを検出中…")
        self.music_auto_status.set(
            "楽曲を解析中…（BPM・盛り上がり・ビート）")
        pass

        def worker():
            try:
                result, energy, analysis, total = self._detect_climax_sync(music)
                self.messages.put(
                    ("climax_detected",
                     (result, energy, analysis, music, total)))
            except Exception as e:
                self.messages.put(("climax_failed", (str(e), auto)))
        threading.Thread(target=worker, daemon=True).start()
        return True

    def _start_music_auto_analysis(self):
        """Auto-analyse the selected song (step 4), if it is a file.

        Called from the file picker and preset load -- the explicit
        selection actions.  Typing a path does not start a decode;
        the section-06 button remains for that case.
        """
        music = self.fields["music"].get().strip()
        if music and Path(music).is_file():
            return self.detect_climax(auto=True)
        return False

    def _detect_climax_sync(self, music):
        """Decode the whole music file; climax + BPM/beat analysis."""
        from . import media
        ffmpeg, ffprobe = media.tools(prefer_nvenc=False)
        result, energy, _seconds, total, analysis = detect_file(
            music, ffmpeg, ffprobe, return_analysis=True)
        return result, energy, analysis, total

    def _refresh_beat_engine(self):
        """Update the always-visible 音ハメ engine line + button."""
        state=beat_this_env.status()
        self.beat_engine_status.set(beat_this_env.display_text(
            state,last_used=self._beat_last_used))
        if getattr(self,"beat_setup_btn",None) is None:
            return
        if self._beat_setup_running:
            self.beat_setup_btn.configure(
                text="Beat This!導入中…",state="disabled")
        elif beat_this_env.beat_this_disabled():
            self.beat_setup_btn.configure(
                text="Beat This!は無効化されています",state="disabled")
        elif state["state"]=="ready":
            self.beat_setup_btn.configure(
                text="Beat This!導入済み",state="disabled")
        else:
            self.beat_setup_btn.configure(
                text="Beat This!を導入（無料・約200MB超）",
                state="normal")

    def start_beat_this_setup(self):
        """One-click Beat This! setup in a worker thread.

        Downloads are free (approved 2026-12-13); any failure is
        shown in the status line/log and production keeps using
        heuristic estimation.  No command input is ever needed.
        """
        if self._beat_setup_running:
            return False
        self._beat_setup_running=True
        self._refresh_beat_engine()
        self.append("Beat This!の導入を開始します"
                    "（無料ダウンロード・初回のみ）")

        def progress(line):
            # pip is chatty; the log keeps stage/download lines.
            if line.startswith(("Beat This","音ハメ","Downloading",
                                "Installing","Successfully","ERROR")):
                self.messages.put(("beat_setup_progress",line))

        def worker():
            try:
                beat_this_env.run_setup(progress)
                self.messages.put(("beat_setup_done",(True,"")))
            except Exception as e:
                self.messages.put(("beat_setup_done",(False,str(e))))
        threading.Thread(target=worker,daemon=True).start()
        return True

    def _music_section_fields(self):
        try:
            start = float(self.fields["music_start"].get() or 0)
        except ValueError:
            start = 0.0
        try:
            duration = float(self.fields["music_duration"].get() or 0)
        except ValueError:
            duration = 0.0
        return (start, duration) if duration > 0 else None

    def _show_climax(self, result, energy, analysis=None, music=None, total=None):
        """Show a detection result in section 06 (main thread)."""
        if music is not None and self.fields["music"].get().strip() != music:
            # The file changed while decoding: never show another
            # song's BPM/beats as if they belonged to this one.
            self.climax_status.set("盛り上がり：未検出（楽曲が変わりました）")
            self.beat_status.set("BPM・ビート：未検出（楽曲が変わりました）")
            self.music_auto_status.set(
                "楽曲が変わりました。選び直すと自動で解析します")
            return
        section = self._music_section_fields()
        self.climax_state.set_detected(
            result, energy, section, analysis=analysis)
        text = self.climax_state.summary_text()
        note = self.climax_state.section_text()
        self.climax_status.set(f"盛り上がり：{text}" + (f"（{note}）" if note else ""))
        beat_text = self.climax_state.beat_text()
        if total is not None and total > 900:
            beat_text += "\n（先頭900秒のみ分析）"
        self.beat_status.set(beat_text)
        self._music_analyzed_path = music or self.fields["music"].get().strip()
        self.music_auto_status.set(
            music_auto_summary_text(result, analysis)
            + ("（先頭900秒のみ分析）" if total is not None and total > 900
               else ""))
        self._draw_climax_curve()

    def _show_plan_beats(self, plan):
        """Show BPM/beats from a finished plan's own music analysis.

        Plan beat frames are relative to the selected section, so
        they are shifted back to file time for display; the section
        itself is passed so in-section beats are listed too.
        """
        if not isinstance(plan, dict):
            return
        # fix47: the engine line reflects what the last plan
        # actually used, not just what is installed.
        tools=(plan.get("optional_tools") or {}).get("tools") or []
        for row in tools:
            if isinstance(row,dict) and row.get("tool")=="beat_this":
                if row.get("status")=="USED":
                    self._beat_last_used=True
                elif row.get("status") not in (
                        "SKIPPED_SUPPLIED_BEATS",):
                    self._beat_last_used=False
                self._refresh_beat_engine()
                break
        info = plan.get("music_analysis") or {}
        if not isinstance(info, dict) or info.get("bpm") is None:
            return
        try:
            start = float(info.get("start_seconds") or 0)
            bpm = float(info["bpm"])
            beats = tuple(start + float(frame) / 60
                          for frame in plan.get("beat_frames") or ())
            tempo_map = tuple(
                (start + float(s), float(b))
                for s, b in info.get("tempo_map") or ())
            duration = float(plan.get("duration_frames") or 0) / 60
        except (TypeError, ValueError):
            return
        analysis = SimpleNamespace(
            bpm=bpm, beats=beats, tempo_map=tempo_map)
        section = (start, duration) if duration > 0 else None
        self.beat_status.set(beat_summary_text(analysis, section))

    def _draw_climax_curve(self):
        """Draw the energy curve, climax, drop and beat ticks."""
        canvas = self.climax_canvas
        if canvas is None:
            return
        canvas.delete("all")
        energy = self.climax_state.energy
        result = self.climax_state.result
        if not energy:
            return
        w = int(canvas["width"]); h = int(canvas["height"])
        total = len(energy) * 0.5  # seconds per energy bin
        def x(t): return t / total * w
        def y(v): return h - 4 - max(0.0, min(1.0, v)) * (h - 8)
        if result is not None and result.climax_start is not None:
            canvas.create_rectangle(x(result.climax_start), 0,
                                    x(result.climax_end), h,
                                    fill="#fff3cd", outline="")
        analysis = self.climax_state.analysis
        if analysis is not None:
            for i, beat in enumerate(getattr(analysis, "beats", ()) or ()):
                if 0 <= beat <= total:
                    canvas.create_line(
                        x(beat), h - (14 if i % 4 == 0 else 8),
                        x(beat), h,
                        fill="#7aa7c7" if i % 4 == 0 else "#d0d7de",
                        width=1)
        pts = []
        for i, v in enumerate(energy):
            pts.append(x(i * 0.5)); pts.append(y(v))
        if len(pts) >= 4:
            canvas.create_line(pts, fill="#2f6fb2", width=1)
        if result is not None and result.drop_time is not None:
            canvas.create_line(x(result.drop_time), 0, x(result.drop_time), h,
                               fill="red", width=2)

    def _on_music_file_changed(self, *_args):
        """A different song invalidates the displayed detection."""
        if getattr(self, "climax_state", None) is None:
            return
        music = self.fields["music"].get().strip()
        if music == getattr(self, "_music_analyzed_path", ""):
            return
        if self.climax_state.result is None and self.climax_state.analysis is None:
            if music:
                self.music_auto_status.set(
                    "楽曲を選ぶとBPM・盛り上がりを自動で解析します")
            return
        self.climax_state.mark_stale()
        self._music_analyzed_path = ""
        self.climax_status.set("盛り上がり：未検出（楽曲が変わりました）")
        self.beat_status.set(
            "BPM・ビート：未検出（楽曲を選ぶと自動で検出します）")
        self.music_auto_status.set(
            "楽曲が変わりました。選び直すと自動で解析します")
        if self.climax_canvas is not None:
            self.climax_canvas.delete("all")

    def _on_music_field_edited(self, *_args):
        """The user edited music_start/music_duration by hand: turn
        auto-selection off so the next run does not overwrite their
        edit. Programmatic fills (from _apply_music_section) are
        guarded by the state object and do not trigger this."""
        if self.music_section_state.on_field_edited(
                self.music_section_auto.get()):
            self.music_section_auto.set(False)
            self.music_section_status.set(
                self.music_section_state.status)
            self.append("楽曲の区間を手動で編集したため、自動選択をOFFにしました")
        if getattr(self, "climax_state", None) is not None \
                and self.climax_state.analysis is not None:
            section = self._music_section_fields()
            self.climax_state.section = section
            self.beat_status.set(self.climax_state.beat_text())
            note = self.climax_state.section_text()
            text = self.climax_state.summary_text()
            self.climax_status.set(
                f"盛り上がり：{text}" + (f"（{note}）" if note else ""))

    def _apply_music_section(self, plan):
        """Fill the music fields and status from a plan's
        music_section (called on the main thread when a production
        or a draft preview finishes). Manual sections leave the
        fields untouched; auto-selected sections (including
        fallbacks) are written into them, guarded so the edit trace
        does not turn auto off."""
        filled = self.music_section_state.apply_section(
            plan.get("music_section") if isinstance(plan, dict) else None)
        self.music_section_status.set(self.music_section_state.status)
        if filled is None:
            return
        start_text, duration_text = filled
        self.music_section_state.begin_fill()
        try:
            self.fields["music_start"].set(start_text)
            self.fields["music_duration"].set(duration_text)
        finally:
            self.music_section_state.end_fill()

    # ------------------------------------------------------------------
    # Section 07: effects (EffectsState holds the logic; these
    # handlers only mirror it into the Tk widgets).
    # ------------------------------------------------------------------

    def _refresh_effect_widgets(self):
        """Mirror EffectsState into the toggles/sliders/preset combo."""
        current = self.effects_state.effects_dict()
        self._effects_applying = True
        try:
            for name in ADOPTED_EFFECTS:
                self.effects_on[name].set(name in current)
                self.effects_strength[name].set(
                    current.get(name, EFFECT_DEFAULTS[name]))
            self.effects_preset.set(self.effects_state.preset_name)
            self.effects_callout.set(self.effects_state.callout)
        finally:
            self._effects_applying = False

    def _on_effects_preset(self, _event=None):
        """Preset selected: fill the toggles/sliders from it."""
        if self._effects_applying:
            return
        try:
            self.effects_state.set_preset(self.effects_preset.get())
        except ValueError as e:
            messagebox.showwarning("エフェクト", str(e))
            self.effects_preset.set(self.effects_state.preset_name)
            return
        self._refresh_effect_widgets()

    def _on_effect_toggled(self, name):
        """One toggle changed: update the state, refresh the preset
        display (it becomes "カスタム" unless the result matches a
        preset exactly)."""
        if self._effects_applying:
            return
        self.effects_state.set_effect(
            name, self.effects_on[name].get(),
            self.effects_strength[name].get())
        self.effects_preset.set(self.effects_state.preset_name)

    def _on_effect_strength(self, name):
        """One slider moved: same as a toggle change. The Scale
        command fires continuously while dragging; set_effect is
        cheap (a dict update), so no throttling is needed."""
        if self._effects_applying:
            return
        self.effects_state.set_effect(
            name, self.effects_on[name].get(),
            self.effects_strength[name].get())
        self.effects_preset.set(self.effects_state.preset_name)

    def _on_effects_callout(self):
        # fix59 B: kill text abolished, always off.
        self.effects_callout.set(False)
        self.effects_state.callout = False

    def _time_label(self):
        """The clock the manual-kill input uses: match time in replay-only
        (no recording exists), video time otherwise."""
        return "試合時刻" if self.input_mode.get()=="replay_only" else "録画時刻"

    def _replay_only_anchors(self):
        """Identity anchors for replay-only mode: match time IS the timeline.

        Prefers the replay length from the registered scan events JSON
        (exact validation). Without events_json (scan mode: the scan has
        not run yet), falls back to a 2-hour upper bound -- matches are
        at most ~90 minutes, and prepare() re-validates against the real
        replay length (out-of-range kills are warned and dropped, never
        silently kept), so the fallback never produces a wrong plan.
        Returns (anchors, None) or (None, reason).
        """
        from dataclasses import asdict as _asdict

        from .project import load_json, replay_only_sync
        length=None
        events_json=self.fields["events_json"].get().strip()
        if events_json:
            try:
                data=load_json(events_json)
                if isinstance(data,dict) and data.get("length") is not None:
                    length=float(data["length"])
            except Exception:
                length=None
        if length is None:
            length=7200.
        try:
            sync=replay_only_sync(length)
        except Exception as e:
            return None,f"リプレイの長さを確認できませんでした：{e}"
        return _asdict(sync),None

    def _recording_only_anchors(self):
        """Identity anchors for recording-only mode: video time IS match time.

        Probes the recording duration (ffprobe) and builds the same
        identity anchors prepare() uses (frame-quantized length, via
        project.recording_only_sync). Returns (anchors, None) or
        (None, reason). Probed on each call (ffprobe is fast) so a
        replaced recording can never reuse stale anchors.
        """
        from dataclasses import asdict as _asdict

        from . import media
        from .project import VIDEO, recording_only_sync
        recording = self.fields["recording"].get().strip()
        if not recording:
            return None, "録画を登録してください"
        try:
            ffmpeg, ffprobe = media.tools(prefer_nvenc=False)
            video = media.local_file(recording, VIDEO)
            source_info = media.probe(video, ffprobe)
            sync = recording_only_sync(media.duration(source_info, "video"))
        except Exception as e:
            return None, f"録画の長さを確認できませんでした：{e}"
        return _asdict(sync), None

    def _display_anchors(self):
        """Anchors for the event-list display (video-time column).

        Recording-only: identity anchors from the recording length
        (video time IS match time). Otherwise the manual anchors from
        the fields (None when not entered -- rows show "—" as before).
        A probe failure also yields None (rows show "—", no crash).
        """
        if self.input_mode.get() == "recording_only":
            anchors, _error = self._recording_only_anchors()
            return anchors
        if self.input_mode.get() == "replay_only":
            anchors, _error = self._replay_only_anchors()
            return anchors
        return self._anchors_dict()

    def _manual_anchors(self, action="手動追加"):
        """Return (anchors, error) for manual kill add/edit.

        replay_only: identity anchors from the replay length (match time
        IS the input -- no recording, no manual sync to enter).
        recording_only: identity anchors from the recording length
        (video time IS match time -- no manual sync to enter).
        auto_sync on: use the cached derived_sync, detecting on demand
        (synchronously; the heavy OCR runs once per project and is
        then cached). auto_clock on: refuse, as before (no manual
        anchor exists). Otherwise: manual anchors from the fields.
        Returns (None, message) on failure.
        """
        if self.input_mode.get() == "replay_only":
            anchors, error = self._replay_only_anchors()
            if error is not None:
                return None, error
            return anchors, None
        if self.input_mode.get() == "recording_only":
            anchors, error = self._recording_only_anchors()
            if error is not None:
                return None, error
            return anchors, None
        if self.auto_sync.get():
            sync, error = self._detect_sync_sync(
                lambda s: (self.sync_status.set(s),
                           self.root.update_idletasks()))
            if error is not None:
                return None, f"自動同期に失敗しました：{error}。手動アンカー（試合の時刻と録画の時刻の対応）を入力してください"
            return asdict(sync), None
        if self.auto_clock.get():
            return None, f"{action}は手動の時刻合わせが必要です。自動同期をオフにして、試合の時刻と録画の時刻の対応（A/B）を入力してください"
        anchors = self._anchors_dict()
        if anchors is None:
            return None, "試合の時刻と録画の時刻の対応（A/B）を数値で入力してください"
        return anchors, None

    def _manual_fail(self,msg,title="手動追加"):
        self.manual_status.set(msg);self.append(msg)
        messagebox.showwarning(title,msg)

    def _manual_path(self):
        return manual_events_path_for(self.fields["events_json"].get(),self.fields["recording"].get(),
                                      self.fields["replay"].get())

    def _anchors_dict(self):
        """Manual sync anchors from the GUI fields, or None when not numeric."""
        try:
            return {k:float(self.fields[k].get()) for k in ("match0","video0","match1","video1")}
        except (TypeError,ValueError):
            return None

    def _ensure_manual_loaded(self):
        """Load the saved manual-events file once per path, before mutating.

        Step 3 never loaded the file, so a new session would silently
        overwrite the previous session's file on the next save. This loads
        it the first time the list is needed (when the in-memory list is
        empty and a file exists for the current path). Returns True when the
        in-memory list is safe to use, False when loading failed.
        """
        path=self._manual_path()
        if path is None or path==self._manual_loaded_path:
            return True
        if self.manual_events:
            # Unsaved in-memory entries for another path: keep them, do not
            # silently replace. The user can reload explicitly.
            self._manual_loaded_path=path
            return True
        if not os.path.exists(path):
            self._manual_loaded_path=path
            return True
        try:
            entries,notes=load_manual_file(path)
        except (OSError,ValueError) as e:
            self._manual_fail(f"手動イベントの読み込みに失敗しました：{e}","手動イベント")
            return False
        self.manual_events=entries
        self.manual_notes=notes
        self._manual_loaded_path=path
        self.refresh_manual_list()
        self.manual_status.set(f"手動イベントを読み込みました：{len(entries)}件")
        return True

    def load_manual_events(self):
        """Explicit reload of the saved manual-events file for the current path."""
        if self.running:return
        path=self._manual_path()
        if path is None:
            self._manual_fail("録画・リプレイ・スキャンイベントのいずれかを登録してください","手動イベント");return
        if not os.path.exists(path):
            self._manual_fail(f"手動イベントファイルがありません：{path}","手動イベント");return
        if self.manual_events and not messagebox.askyesno(
                "一覧を読み込み","編集中の手動イベント一覧を破棄して、保存済みのファイルを読み込みますか？"):
            return
        try:
            entries,notes=load_manual_file(path)
        except (OSError,ValueError) as e:
            self._manual_fail(f"手動イベントの読み込みに失敗しました：{e}","手動イベント");return
        self.manual_events=entries
        self.manual_notes=notes
        self._manual_loaded_path=path
        self.refresh_manual_list()
        msg=f"手動イベントを読み込みました：{len(entries)}件／{path}"
        self.manual_status.set(msg);self.append(msg)

    def refresh_manual_list(self):
        """Rebuild the event-list display from the in-memory entries.

        Does not touch manual_status: callers set their own message (add /
        edit / delete / load) and the row count is visible in the tree.
        Out-of-range rows (a stale entry after re-anchoring) are flagged
        in the kind column.
        """
        if getattr(self,"manual_tree",None) is None:
            self.manual_status.set(f"手動追加：{len(self.manual_events)}件")
            return
        for item in self.manual_tree.get_children():
            self.manual_tree.delete(item)
        rows=list_rows(self.manual_events,self.manual_notes,self._display_anchors())
        for row in rows:
            video="—" if row["video_time"] is None else f"{row['video_time']:.3f}"
            match="—" if row["match_time"] is None else f"{row['match_time']:.3f}"
            killer=row["killer"] or "—"
            victim=row["victim"] or "—"
            kind=row["kind"]
            if row["action"]=="edit" and row["event_id"] is not None:
                kind=f"修正 #{row['event_id']}"
            if row["out_of_range"]:
                kind+="（範囲外）"
            self.manual_tree.insert("", "end", iid=row["id"], values=(
                video,match,killer,victim,kind,row["note"]))

    def save_manual_events(self):
        """Write the in-memory manual-events list (+ notes) to its JSON file. Returns the path, or None."""
        path=self._manual_path()
        if path is None:return None
        try:
            save_manual_file(path,self.manual_events,self.manual_notes)
        except OSError as e:
            msg=f"手動イベントの保存に失敗しました：{e}"
            self.manual_status.set(msg);self.append(msg)
            return None
        self._manual_loaded_path=path
        return path

    def add_manual_kill(self):
        """Step 3 add-only: video time -> match time -> validate -> save. No edit/delete yet."""
        if self.running:return
        if not self._ensure_manual_loaded():return
        label=self._time_label()
        raw=self.kill_video_time.get().strip()
        try:video_time=float(raw)
        except (TypeError,ValueError):
            self._manual_fail(f"{label}は数値で入力してください（入力：{raw!r}）");return
        anchors,error=self._manual_anchors()
        if error is not None:
            self._manual_fail(error);return
        aliases=[a.strip() for a in self.fields["aliases"].get().split(",") if a.strip()]
        killer=self.kill_killer.get().strip() or (aliases[0] if aliases else "")
        victim=self.kill_victim.get().strip()
        try:
            entries,match_time,warnings=build_manual_add(self.manual_events,video_time,anchors,killer,victim)
        except ValueError as e:
            self._manual_fail(str(e));return
        self.manual_events=entries
        path=self.save_manual_events()
        if self.input_mode.get()=="replay_only":
            msg=(f"手動キルを追加しました：試合 {match_time:.3f}秒（{killer} → {victim}）／計 {len(self.manual_events)}件")
        else:
            msg=(f"手動キルを追加しました：録画 {video_time}秒 → 試合 {match_time:.3f}秒（{killer} → {victim}）／計 {len(self.manual_events)}件")
        if warnings:msg+="／注意："+"；".join(warnings)
        if path:msg+=f"／保存：{path}"
        else:msg+="／保存先が決まらずメモリのみに保持しています（録画またはスキャンイベントを登録してください）"
        self.manual_status.set(msg);self.append(msg)
        self.refresh_manual_list()
        self._mark_preview_stale()
        self.kill_video_time.set("")

    def _selected_manual_row(self):
        """The selected list row's entry dict, or None (with a warning)."""
        if getattr(self,"manual_tree",None) is None:
            self._manual_fail("手動イベントの一覧編集は廃止されました","手動修正");return None
        selected=self.manual_tree.selection()
        if not selected:
            self._manual_fail("一覧から修正・削除するイベントを選択してください","手動修正");return None
        entry_id=selected[0]
        for entry in self.manual_events:
            if isinstance(entry,dict) and entry.get("id")==entry_id:
                return entry
        self._manual_fail(f"手動イベント {entry_id!r} が見つかりません","手動修正");return None

    def _manual_edit_dialog(self,title,rows):
        """Small edit dialog. rows: [(label, initial, width)]. Returns the
        entered values as a list, or None when cancelled."""
        dlg=tk.Toplevel(self.root);dlg.title(title);dlg.transient(self.root)
        panel=ttk.Frame(dlg,padding=12);panel.pack(fill="both",expand=True)
        variables=[]
        for i,(label,initial,width) in enumerate(rows):
            ttk.Label(panel,text=label).grid(row=i,column=0,sticky="w",pady=2)
            var=tk.StringVar(value=initial)
            ttk.Entry(panel,textvariable=var,width=width).grid(row=i,column=1,sticky="ew",pady=2)
            variables.append(var)
        result={"values":None}
        def ok():
            result["values"]=[v.get() for v in variables]
            dlg.destroy()
        ttk.Button(panel,text="確定",command=ok).grid(row=len(rows),column=1,sticky="e",pady=(8,0))
        ttk.Button(panel,text="キャンセル",command=dlg.destroy).grid(row=len(rows),column=0,sticky="w",pady=(8,0))
        panel.columnconfigure(1,weight=1)
        dlg.protocol("WM_DELETE_WINDOW",dlg.destroy)
        dlg.grab_set();self.root.wait_window(dlg)
        return result["values"]

    def edit_manual_kill(self):
        """Step 4 edit: change the selected manual event's time/names/note."""
        if self.running:return
        if not self._ensure_manual_loaded():return
        entry=self._selected_manual_row()
        if entry is None:return
        anchors,error=self._manual_anchors("手動修正")
        if error is not None:
            self._manual_fail(error,"手動修正");return
        rows=list_rows([entry],self.manual_notes,anchors)
        current_video=rows[0]["video_time"] if rows else None
        initial_video=f"{current_video:.3f}" if current_video is not None else ""
        note=self.manual_notes.get(entry["id"],"")
        label=self._time_label()
        if entry.get("action")=="edit":
            values=self._manual_edit_dialog("手動イベントの修正（スキャナ時刻の訂正）",[
                (f"新しい{label}（秒）",initial_video,14),
                ("備考",note,40)])
            if values is None:return
            killer=victim=None
        else:
            values=self._manual_edit_dialog("手動イベントの修正",[
                (f"新しい{label}（秒）",initial_video,14),
                ("キラー",entry.get("killer",""),18),
                ("ビクティム",entry.get("victim",""),18),
                ("備考",note,40)])
            if values is None:return
            killer,victim=values[1],values[2]
        try:video_time=float(values[0].strip())
        except (TypeError,ValueError):
            self._manual_fail(f"{label}は数値で入力してください（入力：{values[0]!r}）","手動修正");return
        try:
            entries,notes_update,match_time,warnings=build_manual_edit(
                self.manual_events,entry["id"],video_time,anchors,
                killer=killer,victim=victim,note=values[-1])
        except ValueError as e:
            self._manual_fail(str(e),"手動修正");return
        self.manual_events=entries
        if notes_update is not None:
            ident,text=notes_update
            if text:self.manual_notes[ident]=text
            else:self.manual_notes.pop(ident,None)
        path=self.save_manual_events()
        if self.input_mode.get()=="replay_only":
            msg=(f"手動イベントを修正しました：{entry['id']} 試合 {match_time:.3f}秒／計 {len(self.manual_events)}件")
        else:
            msg=(f"手動イベントを修正しました：{entry['id']} 録画 {video_time}秒 → 試合 {match_time:.3f}秒／計 {len(self.manual_events)}件")
        if warnings:msg+="／注意："+"；".join(warnings)
        if path:msg+=f"／保存：{path}"
        self.manual_status.set(msg);self.append(msg)
        self.refresh_manual_list()
        self._mark_preview_stale()

    def delete_manual_kill(self):
        """Step 4 delete: remove the selected manual event from the list/file."""
        if self.running:return
        if not self._ensure_manual_loaded():return
        entry=self._selected_manual_row()
        if entry is None:return
        if entry.get("action")=="edit":
            summary=f"スキャナイベント #{entry.get('event_id')} の時刻訂正（{entry['id']}）"
        else:
            summary=f"{entry.get('killer')} → {entry.get('victim')}（試合 {entry.get('time')}秒、{entry['id']}）"
        if not messagebox.askyesno("手動イベントの削除",f"次の手動イベントを削除しますか？\n{summary}"):
            return
        try:
            entries=apply_manual_delete(self.manual_events,entry["id"])
        except ValueError as e:
            self._manual_fail(str(e),"手動削除");return
        self.manual_events=entries
        self.manual_notes.pop(entry["id"],None)
        path=self.save_manual_events()
        msg=f"手動イベントを削除しました：{entry['id']}／残り {len(self.manual_events)}件"
        if path:msg+=f"／保存：{path}"
        self.manual_status.set(msg);self.append(msg)
        self.refresh_manual_list()
        self._mark_preview_stale()

    def add_scanner_edit(self):
        """Step 4 scanner correction: new time for a scanner event_id."""
        if self.running:return
        if not self._ensure_manual_loaded():return
        anchors,error=self._manual_anchors("手動修正")
        if error is not None:
            self._manual_fail(error,"手動修正");return
        values=self._manual_edit_dialog("スキャナ時刻の修正",[
            ("スキャナのイベントID", "",14),
            (f"新しい{self._time_label()}（秒）","",14),
            ("備考","",40)])
        if values is None:return
        try:event_id=int(values[0].strip())
        except (TypeError,ValueError):
            self._manual_fail(f"イベントIDは0以上の整数で入力してください（入力：{values[0]!r}）","手動修正");return
        try:video_time=float(values[1].strip())
        except (TypeError,ValueError):
            self._manual_fail(f"{self._time_label()}は数値で入力してください（入力：{values[1]!r}）","手動修正");return
        try:
            entries,notes_update,match_time,warnings=build_scanner_edit(
                self.manual_events,event_id,video_time,anchors,note=values[2])
        except ValueError as e:
            self._manual_fail(str(e),"手動修正");return
        self.manual_events=entries
        if notes_update is not None:
            ident,text=notes_update
            if text:self.manual_notes[ident]=text
            else:self.manual_notes.pop(ident,None)
        path=self.save_manual_events()
        if self.input_mode.get()=="replay_only":
            msg=(f"スキャナイベント #{event_id} の時刻を修正しました：試合 {match_time:.3f}秒／計 {len(self.manual_events)}件")
        else:
            msg=(f"スキャナイベント #{event_id} の時刻を修正しました：録画 {video_time}秒 → 試合 {match_time:.3f}秒／計 {len(self.manual_events)}件")
        if warnings:msg+="／注意："+"；".join(warnings)
        if path:msg+=f"／保存：{path}"
        self.manual_status.set(msg);self.append(msg)
        self.refresh_manual_list()
        self._mark_preview_stale()

    def pick(self,key,types):
        v=filedialog.askopenfilename(filetypes=[*types,("すべて","*.*")])
        if v:
            if key in ("recording","music","replay") and self.fields[key].get()!=v:
                # A replaced asset changes the plan: the draft is stale.
                self._mark_preview_stale()
            if key=="recording" and self.fields[key].get()!=v:
                # A new recording invalidates the auto-detected sync:
                # never apply a sync detected for another file. It also
                # ends preset manual-equivalent mode: restored anchors
                # belong to the preset's recording, not this one. (A
                # loaded dor state is invalidated by the field-match
                # decision at start, design 3.2.)
                self.derived_sync.clear()
                self.sync_status.set("")
                self._preset_manual_ok=False
            if key=="events_json" and self.fields[key].get()!=v:
                self._preset_manual_ok=False
            if key in ("recording","replay","events_json") \
                    and self.fields[key].get()!=v:
                self._invalidate_combined(
                    "素材が変わったため、確認し直してください")
            self.fields[key].set(v)
            if key=="music":
                # Step 4: selecting a song starts BPM / climax /
                # beat analysis in the background (main summary).
                self._start_music_auto_analysis()
            if key in ("events_json","recording"):
                # A previous session's manual-events file, if any, becomes
                # visible in the list as soon as the path is known.
                if self._ensure_manual_loaded():
                    self.refresh_manual_list()
    def pick_output(self):
        """Pick the destination folder; naming is automatic."""
        v=filedialog.askdirectory(title="保存先フォルダを選択")
        if v:self.output_dir.set(v)

    def _auto_output(self, values):
        """App-decided output path inside the chosen folder."""
        champion=""
        for flow in (self.dor_flow,self.replay_flow):
            selected=getattr(flow,"selected",None)
            if selected is not None and getattr(selected,"champion",""):
                champion=selected.champion;break
        return auto_output_path(
            self.output_dir.get().strip(),champion=champion,
            recording_path=values.get("recording",""),
            output_mode=self.output_mode.get())
    def _on_mode_changed(self):
        """Mode radio changed: enable/disable the instruction entry and
        show the partial-mode guidance. In おまかせ the entry is
        disabled so an instruction can never be typed and then
        silently ignored; it is re-enabled in 指示する / 部分修正."""
        entry=getattr(self,"_instruction_entry",None)
        note=getattr(self,"_mode_note",None)
        mode=self.mode.get()
        if entry is not None:
            entry.configure(state="disabled" if mode==MODE_AUTO else "normal")
        if note is not None:
            note.configure(text=("部分修正はメイン画面の「部分修正」"
                                 "「手動イベントで再計画」ボタンから行います。"
                                 "「Montage制作開始」は部分修正モードでは始まりません。"
                                 if mode=="partial" else ""))

    def settings(self,revision=False,capture_scope=None):
        # Production mode (design section 5.4): おまかせ ignores the
        # instruction field; 指示する / 部分修正 use it as-is.
        opts={"instruction":instruction_for_mode(self.mode.get(),self.instruction.get()),"preset":self.preset.get()}
        # Effective capture scope: the caller may override it (the
        # simple flow decides it from the input mode, design 6.5).
        scope=capture_scope if capture_scope is not None else self.capture_scope.get()
        if self.model.get():
            if revision:raise ValueError("部分修正ではルール演出を使用します。AIをなしにしてください")
            if not messagebox.askyesno("ローカルAI使用確認","導入済み・起動済みのローカルOllamaを撮影前に1回だけ使います（演出判断のみ、終了後に解放してから撮影）。許可しますか？"):
                return None
            opts["model"]=self.model.get()
        if scope!="off":
            ledger={}
            combined_note=""
            if scope=="auto" and not revision:
                combined_note+=("\n撮影はおまかせです：撮影できるショット"
                                "だけ3D撮影し、できないショットは録画映像"
                                "のままにします（理由はログとmanifestに"
                                "残ります）。撮影できるショットが1つも"
                                "なければ制作を止めます。")
            if self.material_source.get()=="combined" \
                    and self.combined_state.verified:
                combined_note+=("\n同じ試合の確認："
                               +self.combined_state.report.summary()
                               +"\n撮影直前にもう一度スキャンして照合します。")
            if self._is_simple_mode():
                # Simple mode has no approval checkboxes on screen: the
                # one confirmation dialog IS the approval for this
                # production (design 6.5, resolving design Q6). It is
                # recorded for the selected player's side; both sides
                # when no player is selected (e.g. a hand-typed target
                # from the detailed screen). Never skipped in simple mode.
                if not messagebox.askyesno("実機撮影の個別確認",
                    "今回登録したROFLと録画・スキャンが同じ試合ですか？ 対応リプレイを開いていますか？ 一時停止・1倍速と、選択した対象を追従する手動カメラ（上からの視点）はアプリが自動で設定し、撮影カメラはキルシーンごとに選びます（lolnamシネマ／三人称追従／手動カメラ上からの視点）。HUDは体力バーだけ残します。他のカメラアプリを閉じましたか？ この1回の撮影を許可しますか？"+combined_note):
                    return None
                side=self.replay_flow.target_side()
                ledger={side:list(SCENE_STYLES)} if side else {"BLUE":list(SCENE_STYLES),"RED":list(SCENE_STYLES)}
            else:
                if self.approved_blue.get():ledger["BLUE"]=list(SCENE_STYLES)
                if self.approved_red.get():ledger["RED"]=list(SCENE_STYLES)
                if revision and scope=="scan":raise ValueError("部分修正で新規イベント取得はできません")
                if scope!="scan" and not ledger:raise ValueError("実機目視で承認済みのサイドが必要です")
                if not messagebox.askyesno("実機撮影の個別確認",
                    "今回登録したROFLと録画・スキャンが同じ試合ですか？ 対応リプレイを開いていますか？ 一時停止・1倍速と、選択した対象を追従する手動カメラ（上からの視点）はアプリが自動で設定し、撮影カメラはキルシーンごとに選びます（lolnamシネマ／三人称追従／手動カメラ上からの視点）。HUDは体力バーだけ残します。他のカメラアプリを閉じましたか？ この1回の撮影を許可しますか？"+combined_note):
                    return None
            opts["capture"]={"scope":"changed" if revision else scope,
                             "confirmed_same_replay":True,"confirmed_exclusive":True,"approved":ledger}
        return opts

    def _launch(self,job):
        # ``job`` runs in the worker thread, so anything it reads
        # (including lambda arguments, which are only evaluated when
        # the worker calls the lambda) must be snapshotted by the
        # caller on this main thread first -- never Tk vars or
        # mutable GUI state objects such as effects_state.
        self.running=True;self.stop.clear()
        self.preview_build_btn.configure(state="disabled")
        # The simple frame's start / one-click / stop buttons mirror the
        # detailed actions frame (same job, same states).
        self.simple_btn.configure(state="disabled");self.simple_oneclick_btn.configure(state="disabled")
        self.simple_cancel_btn.configure(state="normal")
        self.result=None;self.status.set("素材を確認しています")
        self._set_production_progress(0,"準備中")
        def worker():
            try:self.messages.put(("result",job(self.stop,lambda s:self.messages.put(("progress",s)))))
            except Exception as e:self.messages.put(("error",str(e)))
        threading.Thread(target=worker,daemon=False).start()

    def cancel(self):
        if self.running:
            self.stop.set()
            self.append("停止予約: 実行中のFFmpeg処理が終了した安全境界、または撮影停止時に止めます。")

    def start(self):
        if self.running:return
        # fix71 (Qwen): LUT auto-select visibility
        if self.effects_state.is_auto:
            self.append("エフェクト「おまかせ」: LUTはシーンに応じて自動選択されます")
            self.append("  - キルシーン → warm（暖色強調）")
            self.append("  - 通常シーン → greencut（緑抑え）")
        else:
            self.append("エフェクト「手動」: 統一グレードが適用されます")
        if self._preview_building:
            messagebox.showwarning("下書きプレビュー","下書きプレビューの作成中です。終わってから制作を開始してください");return
        # Simple mode (design 1.3): the production mode is forced to
        # おまかせ here as well as in the toggle, so a preset applied
        # by one-click cannot smuggle another mode into the simple flow.
        if self._is_simple_mode():
            self.mode.set(MODE_AUTO)
            self._hide_simple_sync_fail()
        # Production mode (design section 5.4): 部分修正 is a導線 to
        # the revision buttons and never starts a full production.
        ok,msg=mode_allows_production(self.mode.get())
        if not ok:
            messagebox.showwarning("制作モード",msg);return
        # Load a previous session's manual-events file before deciding
        # whether one exists: pick() only auto-loads when the path comes
        # from the file dialog, so a typed-in path would otherwise leave
        # the saved file silently ignored by prepare(). A load failure
        # aborts here (fail loudly) instead of producing a plan without
        # the user's manual kills.
        if not self._ensure_manual_loaded():return
        roster=self._different_match_roster()
        if roster is not None:
            # fix39: stop before production (and before any scan
            # it would trigger) with plain guidance.
            self.combined_status.set("同じ試合の確認："+roster.guidance())
            self.append(roster.guidance())
            messagebox.showwarning("同じ試合の確認",roster.guidance())
            return
        values={k:v.get() for k,v in self.fields.items()}
        values["include_deaths"]=self.deaths.get()
        values["scene_scope"]=self.simple_scene_scope.get()
        values["lead_in_sec"]=self.lead_in_sec.get()
        values["lead_out_sec"]=self.lead_out_sec.get()
        values["style_preset"]=self.style_preset.get()
        values["include_assists"]=(
            self.simple_scene_scope.get()=="kill_assist")
        values["auto_clock"]=self.auto_clock.get()
        values["auto_sync"]=self.auto_sync.get()
        values["same_match"]=self.same_match.get()
        values["input_mode"]=self.input_mode.get()
        values["allow_event_scan"]=self.capture_scope.get()!="off"
        values["climax_align"]=self.climax_align.get()
        values["climax_override"]=self.climax_override.get()
        values["music_section_auto"]=self.music_section_auto.get()
        values["encoder_policy"]=self.encoder_policy.get()
        values["output_mode"]=self.output_mode.get()
        values["multiangle"]=self.multiangle.get()
        values["replayonly"]=self.replayonly.get()
        values["hp_bars"]=self.hp_bars.get()
        values["project_preset"]=self.selected_preset.get()
        if not self._apply_simple_sync(values):return
        # dor.gg sync decision (design 3.2): when the dor material /
        # loaded dor data is active, production uses the JSON offset
        # anchors -- never OCR, never empty manual anchors. The
        # precheck (capture guard, extreme-offset confirmation,
        # producible kills) runs before any filming approval dialog.
        dor_state,dor_error=self._apply_dor_sync(values)
        if dor_error:
            messagebox.showwarning("入力不足",dor_error);return
        if dor_state:
            values["allow_event_scan"]=(dor_state=="combined")
            proceed,precheck_error=self._dor_precheck(dor_state)
            if not proceed:
                if precheck_error:
                    messagebox.showwarning("入力不足",precheck_error)
                return
        try:
            project=project_from_fields(values)
            if dor_state and self.dor_flow.clip_spec() is not None:
                project["dor_clips"]=self.dor_flow.clip_spec()
            if project.get("input_mode")=="recording_only":
                # Manual kills are the only event source: refuse to
                # start with none (same fail-loud rule as a failed
                # manual save -- never produce a plan that silently
                # drops what the user entered, or in this case an
                # empty plan). 3D capture is not available without a
                # replay, so a capture scope other than "off" is
                # refused instead of silently ignored. Simple mode
                # always uses scope "off" here (see below), so the
                # stored scope is only checked in detailed mode.
                if not self.manual_events:
                    raise ValueError("録画のみモードでは手動キルが少なくとも1件必要です。先にキル時刻を追加してください")
                if self.capture_scope.get()!="off" and not self._is_simple_mode():
                    raise ValueError("録画のみモードでは3D撮影はできません。撮影を「off」にしてください")
            if project.get("input_mode")=="replay_only" and not self._is_simple_mode():
                # Replay-only has no recording: the filmed take IS the
                # footage, so filming is required. Scope "scan" only
                # acquires events (no footage) and is refused here with
                # a clear message instead of failing later in rendering.
                # Simple mode always films everything (effective scope
                # "all", see below), so this check is detailed-only.
                if self.capture_scope.get()=="off":
                    raise ValueError("リプレイモードでは3D撮影が必要です。撮影を first / all にしてください")
                if self.capture_scope.get() not in ("first","all"):
                    # auto keeps unfilmable shots as recording footage,
                    # which replay-only does not have.
                    raise ValueError("リプレイモードでは撮影 scope は first / all にしてください（scan / auto では映像ができません）")
            if values["auto_sync"] and project.get("input_mode")=="both":
                # A cached auto-detected Sync is passed as manual anchors
                # (with sync_method recorded), so prepare() does not run
                # the heavy OCR a second time. Without a cache the
                # project keeps auto_sync=True and prepare() detects it.
                cached=self.derived_sync.get(values["recording"])
                if cached is not None:
                    project["sync"]=asdict(cached)
                    project["sync_method"]="AUTO_CLOCK_OCR"
                    project.pop("auto_sync",None)
            if self.manual_events:
                mpath=self.save_manual_events()
                if mpath is None:raise ValueError("手動イベントの保存に失敗したため、制作を開始しません")
                project["manual_events_json"]=mpath
            if self.output_dir.get().strip():
                values["output"]=self._auto_output(values)
                self.fields["output"].set(values["output"])
                self.append(f"保存先：{values['output']}")
            if not values["output"]:raise ValueError("保存先フォルダを選択してください")
            # Simple mode (design 6.5): the capture scope is decided by
            # the input mode -- replay_only films everything ("all"),
            # otherwise no filming ("off"). The stored capture_scope var
            # is untouched; settings() takes the effective scope.
            if self._is_simple_mode():
                if dor_state=="combined":
                    # Step 2: おまかせ -- film every filmable shot,
                    # keep the rest as recording footage.
                    effective_scope="auto"
                elif project.get("input_mode")=="replay_only":
                    effective_scope="all"
                else:
                    effective_scope="off"
                opts=self.settings(capture_scope=effective_scope)
            else:
                opts=self.settings()
            if opts is None:return
            # One-click: auto-save the started settings as _last.json
            # (design section 5.2). A save failure is logged, never
            # blocks the production itself.
            self._save_last_preset(values["output"])
        except (ValueError,TypeError) as e:
            messagebox.showwarning("入力不足",str(e));return
        # Simple mode: unchecked kills in the kill list are excluded
        # from the plan (the active material flow tracks the checkbox
        # state). The export file itself is never filtered (the filming
        # identity check needs the full match set); the exclusion is
        # applied at the plan level by prepare(). Detailed mode has no
        # kill-list checkboxes, so nothing is excluded there.
        excluded = kill_exclude_event_ids(self._active_kill_flow(),
                                          self._is_simple_mode())
        # State the scene scope in the log before launching, so it
        # is visible before production starts, not only inside it.
        self.append(SCENE_SCOPE_LOG.get(
            self.simple_scene_scope.get(),
            SCENE_SCOPE_LOG["auto"]))
        # Snapshot effects on the main thread: the lambda body is
        # evaluated in the worker thread, where reading the mutable
        # effects_state would race the GUI.  (instruction / preset /
        # model / capture scope are already snapshotted into opts
        # by settings() above, on this thread.)
        effects_snapshot=dict(self.effects_state.effects_dict())
        callout_snapshot=False  # fix59 B: kill text abolished
        effects_auto_snapshot=self.effects_state.is_auto
        self._launch(lambda stop,progress:produce(project,values["output"],stop=stop,progress=progress,
                                                  exclude_event_ids=excluded,
                                                  effects=effects_snapshot,
                                                  callout=callout_snapshot,
                                                  effects_auto=effects_auto_snapshot,**opts))

    def start_revision(self):
        if self.running:return
        if self._preview_building:
            messagebox.showwarning("下書きプレビュー","下書きプレビューの作成中です。終わってから部分修正を開始してください");return
        manifest=filedialog.askopenfilename(title="旧制作フォルダのmanifest.json",filetypes=[("JSON","*.json")])
        if not manifest:return
        try:interval=revision_range(self.instruction.get())
        except ValueError as e:messagebox.showwarning("修正範囲",str(e));return
        begin=simpledialog.askfloat("部分修正","開始秒（出力動画基準）",minvalue=0,
                                    initialvalue=interval[0] if interval else 0,parent=self.root)
        if begin is None:return
        end=simpledialog.askfloat("部分修正","終了秒（交差するショットをまとめて更新）",minvalue=0,
                                  initialvalue=interval[1] if interval else begin+1,parent=self.root)
        if end is None:return
        output=filedialog.asksaveasfilename(defaultextension=".mp4",filetypes=[("MP4","*.mp4")],confirmoverwrite=False)
        if not output:return
        try:
            opts=self.settings(revision=True)
            if opts is None:return
            if opts.get("capture"):
                factor=simpledialog.askfloat("カメラ強度","変更倍率0〜1.6（1=現状、キャンセルで中止）",
                                             minvalue=0,maxvalue=1.6,initialvalue=1,parent=self.root)
                if factor is None:return
                opts["camera_factor"]=factor
        except (ValueError,TypeError) as e:
            messagebox.showwarning("入力不足",str(e));return
        self._launch(lambda stop,progress:revise(manifest,output,begin,end,stop=stop,progress=progress,**opts))

    def start_events_revision(self):
        """Step 6: re-plan from the current manual-events file and re-render.

        Picks up manual adds/edits/deletes saved in the manual-events
        file and builds a revised production (new manifest linked to the
        parent). The parent manifest/MP4/segments are never modified.
        Recording-only productions; a parent with 3D captures is refused
        loudly by revise_events (capture remapping is a later milestone).
        No Ollama and no new 3D capture here, same as start_revision:
        a selected model or a capture scope other than "off" is refused
        with a warning instead of being silently ignored.
        """
        if self.running:return
        if self._preview_building:
            messagebox.showwarning("下書きプレビュー","下書きプレビューの作成中です。終わってから再計画を開始してください");return
        if not self._ensure_manual_loaded():return
        if self.model.get():
            messagebox.showwarning("入力不足","手動イベントの再計画ではルール演出を使用します。AIをなしにしてください");return
        if self.capture_scope.get()!="off":
            messagebox.showwarning("入力不足","手動イベントの再計画では新規3D撮影は行いません。撮影は「off」にしてください");return
        manifest=filedialog.askopenfilename(title="旧制作フォルダのmanifest.json",filetypes=[("JSON","*.json")])
        if not manifest:return
        mpath=self._manual_path()
        if self.manual_events:
            # Save the in-memory list first so the file on disk reflects
            # the GUI state revise_events() will read.
            saved=self.save_manual_events()
            if saved is None:
                messagebox.showwarning("手動イベント","手動イベントの保存に失敗したため、再計画を開始しません");return
            mpath=saved
        elif mpath is None or not os.path.exists(mpath):
            messagebox.showwarning("手動イベント","手動イベントファイルがありません。先にキル時刻を追加・修正して保存してください");return
        output=filedialog.asksaveasfilename(defaultextension=".mp4",filetypes=[("MP4","*.mp4")],confirmoverwrite=False)
        if not output:return
        # Snapshot Tk vars on the main thread: the lambda body is
        # evaluated in the worker thread.
        instruction_snapshot=self.instruction.get()
        preset_snapshot=self.preset.get()
        self._launch(lambda stop,progress:revise_events(
            manifest,output,manual_events_json=mpath,
            instruction=instruction_snapshot,preset=preset_snapshot,
            stop=stop,progress=progress))

    # ------------------------------------------------------------------
    # Project presets and one-click production (design section 5)
    # ------------------------------------------------------------------

    def _collect_preset_values(self,output=""):
        """Plain-dict snapshot of the current GUI settings, in the
        preset payload shape (oneclick.validate_preset_values). The
        output folder comes from the chosen output path when given.
        Approvals are deliberately absent: they are re-taken every
        production and must never be saved or restored."""
        values={k:self.fields[k].get() for k in ("recording","replay","music","reference","events_json","aliases","match0","video0","match1","video1","music_start","music_duration","clock_roi","clock_start","clock_end")}
        out=output or self.fields["output"].get()
        values["output_dir"]=self.output_dir.get().strip() or \
            (str(Path(out).parent) if out else "")
        material=self.material_source.get()
        # Combined filming policy: the main screen films おまかせ
        # (auto), so a combined
        # preset never stores "off" (which could not film at all).
        capture_scope=self.capture_scope.get()
        if material=="combined" and capture_scope not in ("auto","first","all"):
            capture_scope="auto"
        target=None
        if material in ("dor","combined") and self.dor_flow.selected is not None:
            target=self.dor_flow.selected
        elif self.replay_flow.selected is not None:
            target=self.replay_flow.selected
        try:
            excluded=list(self._active_kill_flow().excluded_event_ids())
        except Exception:
            excluded=[]
        values.update({
            "material_source":material,
            "dor_total_json":self.dor_flow.total_events_path or "",
            "dor_clip_json":self.dor_flow.clip_events_path or "",
            "target_riot_id":target.riot_id if target is not None else "",
            # fix63: scene_scope is the saved choice;
            # include_assists keeps its legacy meaning (all
            # assist scenes) for older preset readers.
            "scene_scope":self.simple_scene_scope.get(),
            "include_assists":(
                self.simple_scene_scope.get()=="kill_assist"),
            "excluded_event_ids":excluded,
            "include_deaths":self.deaths.get(),"auto_clock":self.auto_clock.get(),
            # Same-match confirmation is never saved (step 5).
            "auto_sync":self.auto_sync.get(),"same_match":False,
            "input_mode":self.input_mode.get(),
            "climax_align":self.climax_align.get(),"climax_override":self.climax_override.get(),
            "music_section_auto":self.music_section_auto.get(),
            "encoder_policy":self.encoder_policy.get(),"output_mode":self.output_mode.get(),
            "multiangle":self.multiangle.get(),
            "replayonly":self.replayonly.get(),
            "hp_bars":self.hp_bars.get(),
            "preset":self.preset.get(),"instruction":self.instruction.get(),
            "model":self.model.get(),"capture_scope":capture_scope,
            "mode":self.mode.get(),"project_preset":self.selected_preset.get(),
            "effects_preset":self.effects_state.preset_name,
            "effects":self.effects_state.effects_dict(),
            "callout":False})  # fix59 B: kill text abolished
        return values

    def _apply_preset_values(self,values,analyze_music=True):
        """Write validated preset values into the GUI fields. Asset
        fields were already emptied for missing files by
        restore_values(); approvals are reset to False here (they are
        never stored in a preset). The music fields are filled under
        the fill guard so the edit trace does not turn auto-selection
        off, and the auto checkbox is set after the fields."""
        for key in ("recording","replay","music","reference","events_json","aliases","match0","video0","match1","video1","clock_roi","clock_start","clock_end"):
            self.fields[key].set(values[key])
        self.music_section_state.begin_fill()
        try:
            self.fields["music_start"].set(values["music_start"])
            self.fields["music_duration"].set(values["music_duration"])
        finally:
            self.music_section_state.end_fill()
        self.deaths.set(values["include_deaths"])
        self.auto_clock.set(values["auto_clock"])
        self.auto_sync.set(values["auto_sync"])
        # Confirmation/approval state is never restored (step 5):
        # same-match confirmation and filming approvals are re-taken.
        self.same_match.set(False)
        self.replay_flow.same_match_confirmed=False
        # fix63 scene scope in presets: a preset that saved an
        # explicit scene_scope restores exactly that choice
        # (キルだけ / キル＋アシスト included), always shown in
        # the status line and logged.  An old preset without
        # scene_scope cannot tell an untouched default from an
        # explicit キルだけ, so it resets to the new default
        # おまかせ -- never silently to all-assist (2026-12-11:
        # the exported montage was all assist scenes).
        preset_scope=values.get("scene_scope")
        preset_assists=bool(values.get("include_assists",False))
        scope=(preset_scope if preset_scope in SCENE_SCOPES
               else "auto")
        self.simple_scene_scope.set(scope)
        self.simple_include_assists.set(scope!="kill")
        self.simple_scene_status.set(SCENE_SCOPE_STATUS[scope])
        self.dor_flow.set_scene_scope(scope)
        self.replay_flow.set_scene_scope(scope)
        if hasattr(self,"log"):
            if preset_scope in SCENE_SCOPES:
                self.append(
                    "プリセットの場面の選び方を復元しました："
                    +SCENE_SCOPE_STATUS[scope].removeprefix("現在：")
                    .removeprefix("⚠ "))
            elif preset_assists:
                self.append(
                    "プリセットは「キル＋アシスト」でしたが、既定の"
                    "「おまかせ」に戻しました。全アシスト場面を入れる"
                    "場合は「場面の選び方」で選んでください")
        self.input_mode.set(values["input_mode"])
        self.climax_align.set(values["climax_align"])
        self.climax_override.set(values["climax_override"])
        self.music_section_auto.set(values["music_section_auto"])
        self.music_section_status.set(self.music_section_state.MANUAL_STATUS
            if not values["music_section_auto"]
            else MusicSectionState.AUTO_STATUS)
        # Detailed-editing settings are gone: always automatic.
        self.encoder_policy.set("auto")
        self.climax_align.set(True);self.climax_override.set("")
        self.music_section_auto.set(True)
        self.music_section_status.set(MusicSectionState.AUTO_STATUS)
        self.deaths.set(False);self.auto_clock.set(False)
        self.output_dir.set(values.get("output_dir","") or "")
        self.output_mode.set(values["output_mode"])
        self.multiangle.set(values.get("multiangle",True))
        self.replayonly.set(values.get("replayonly",True))
        # fix48: HP bars never restored from a preset (1610 showed
        # all names+HP; default OFF must be thorough).  Explicit
        # checkbox ON on the main screen is the only way.
        if values.get("hp_bars",False) and hasattr(self,"log"):
            self.append(
                "プリセットは体力バー表示でしたが、既定の非表示に"
                "戻しました。表示する場合はチェックを入れてください")
        self.hp_bars.set(False)
        self.preset.set(values["preset"])
        self.instruction.set(values["instruction"])
        self.model.set(values["model"])
        scope=values["capture_scope"]
        if str(values.get("material_source","") or "")=="combined" \
                and scope not in ("auto","first","all"):
            scope="auto"
        self.capture_scope.set(scope)
        self.mode.set(values["mode"])
        self.selected_preset.set(values["project_preset"])
        # Effects: apply per-effect so the preset display is derived
        # (it becomes "カスタム" unless the result matches a preset
        # exactly). The callout flag is restored, the approvals are not.
        for name in ADOPTED_EFFECTS:
            self.effects_state.set_effect(name,name in values["effects"],
                                          values["effects"].get(name,0))
        # おまかせ and 既定 both store an empty effects dict, so the
        # derived name cannot tell them apart: restore the saved
        # preset name explicitly when the effects match it.
        saved_preset=values.get("effects_preset")
        if saved_preset in EFFECT_PRESETS and \
                {k:round(v,2) for k,v in EFFECT_PRESETS[saved_preset].items()} \
                == self.effects_state.effects_dict():
            self.effects_state.set_preset(saved_preset)
        self.effects_state.callout=False  # fix59 B: abolished,
        # even when an old preset saved it on
        self._refresh_effect_widgets()
        self.approved_blue.set(False)
        self.approved_red.set(False)
        self._apply_preset_dor_state(values)
        if analyze_music:
            # A loaded preset's song is a selection too (step 4).
            # One-click passes False: production starts immediately
            # and analyses the song itself, so a background decode
            # would only contend with it.
            self._start_music_auto_analysis()
        self.toggle_input_mode()
        self.toggle_sync_mode()
        self._on_mode_changed()
        self.settings_text.set(f"{self.preset.get()} / 撮影 {self.capture_scope.get()} / AI {self.model.get() or 'なし'} / モード {MODE_LABELS.get(self.mode.get(),self.mode.get())}")

    def _preset_matches_dor(self,values):
        """True when preset fields are exactly the loaded dor data."""
        flow=self.dor_flow
        if flow.export is None or self._dor_export_path is None:
            return False
        if values.get("recording","").strip()!=flow.recording_path:
            return False
        events=values.get("events_json","").strip()
        # A combined preset stores the combined export path; that
        # file is derived from the same recording, so it still
        # matches the loaded dor data even after verification was
        # invalidated (which clears _combined_export_path).
        if events not in (self._dor_export_path,
                          self._combined_export_path or "",
                          str(dor_export_path(flow.recording_path)),
                          str(combined_export_path(
                              flow.recording_path))):
            return False
        for key,path in (("dor_total_json",flow.total_events_path),
                         ("dor_clip_json",flow.clip_events_path)):
            saved=str(values.get(key,"") or "").strip()
            if saved and saved!=path:
                return False
        try:
            return all(abs(float(values[k])-flow.anchors[k])<=0.001
                       for k in ("match0","video0","match1","video1"))
        except (TypeError,ValueError,KeyError):
            return False

    def _preset_keeps_verification(self,values,material):
        """True only when a combined preset is exactly the materials
        already verified in THIS session (step 5).

        Verification itself is never stored in a preset; this only
        avoids throwing away an in-memory verification that still
        covers the very same recording / JSON / ROFL / target.  Any
        difference invalidates it and the user re-verifies.
        """
        if material!="combined" or not self.combined_state.verified:
            return False
        if not self.combined_state.is_current(self.dor_flow,
                                              self.replay_flow):
            return False
        if not self._preset_matches_dor(values):
            return False
        if values.get("replay","").strip()!=self.replay_flow.rofl_path:
            return False
        target=str(values.get("target_riot_id","") or "").strip()
        if target and (self.dor_flow.selected is None
                       or target!=self.dor_flow.selected.riot_id):
            return False
        return True

    def _apply_preset_target_and_exclusions(self,values):
        """Restore preset target + unchecked kills on loaded flows.

        Applied to both flows so the canonical source (dor or scan)
        keeps the same exclusions after verification.  A target that
        is not in a loaded roster is reported, never guessed.
        Returns True when the target was found somewhere loaded.
        """
        target=str(values.get("target_riot_id","") or "").strip()
        excluded=list(values.get("excluded_event_ids") or [])
        found=False
        if target:
            for flow in (self.dor_flow,self.replay_flow):
                player=next((pl for pl in flow.players
                             if pl.riot_id==target),None)
                if player is not None:
                    # Direct assignment: select_player() would reset
                    # the checkbox state we are about to restore.
                    flow.selected=player
                    found=True
            if self.dor_flow.selected is not None \
                    and self.dor_flow.selected.riot_id==target:
                self.fields["aliases"].set(self.dor_flow.aliases_text())
                if getattr(self,"_dor_player_list",None) is not None:
                    self._dor_player_list.selection_clear(0,"end")
                    self._dor_player_list.selection_set(
                        self.dor_flow.players.index(
                            self.dor_flow.selected))
                    self._dor_player_note.configure(
                        text=f"対象：{self.dor_flow.selected.label()}")
            if self.replay_flow.selected is not None \
                    and self.replay_flow.selected.riot_id==target \
                    and getattr(self,"_simple_player_list",None) is not None \
                    and self.replay_flow.players:
                self._simple_player_list.selection_clear(0,"end")
                self._simple_player_list.selection_set(
                    self.replay_flow.players.index(
                        self.replay_flow.selected))
                self._simple_player_note.configure(
                    text=f"対象：{self.replay_flow.selected.label()}")
            if not found:
                self.append(
                    f"プリセットの対象（{target}）が読み込み済みの"
                    "選手一覧にいません。対象を選び直してください")
        for flow in (self.dor_flow,self.replay_flow):
            # The preset is the source of truth for checkbox state:
            # kills unchecked in a previous session but checked in
            # the preset come back checked.
            flow._checked={}
            for event_id in excluded:
                flow.set_checked(event_id,False)
        self._refresh_simple_kill_list()
        return found

    def _clear_dor_state_for_preset(self):
        self.dor_flow=DorFlow()
        self.dor_flow.set_scene_scope(
            self.simple_scene_scope.get())
        self._dor_export_path=None
        self._dor_offset_confirmed=False
        self._dor_kills=[]
        if getattr(self,"_dor_player_list",None) is not None:
            self._dor_player_list.delete(0,"end")
            self._dor_kill_list.delete(0,"end")
            self._dor_warnings_label.configure(text="")
            self._dor_player_note.configure(
                text="録画とJSONを読み込むと、対象が自動で選ばれます")

    def _apply_preset_dor_state(self,values):
        """Reconcile material state with an applied preset (step 5).

        The preset stores the material combination, dor JSON paths,
        target and unchecked kills -- never the same-match
        verification or filming approvals.  Loading therefore
        invalidates verification (unless the preset is exactly the
        materials already verified in this session) and guides the
        user to re-verify; it never falls back to one side silently.
        Legacy presets without material_source keep the old
        inference so they load as they did before step 5.
        """
        self._pending_preset_restore=None
        material=str(values.get("material_source","") or "").strip()
        legacy=material not in ("combined","dor","replay")
        was_combined=self.material_source.get()=="combined"
        matches_dor=self._preset_matches_dor(values)
        if legacy:
            material=("combined" if was_combined else
                      "dor" if matches_dor else
                      "replay" if (values["auto_sync"]
                                   or values["auto_clock"]) else "dor")
        keep=self._preset_keeps_verification(values,material)
        self._material_snapshots={"dor":None,"replay":None,"combined":None}
        self.material_source.set(material)
        self._material_current=material
        if keep:
            # Same materials, still verified in memory: restore the
            # fields to the verified state (combined export etc.).
            self._preset_manual_ok=False
            self.fields["recording"].set(self.dor_flow.recording_path)
            self.fields["events_json"].set(
                self.combined_state.export_path)
            self.fields["replay"].set(self.replay_flow.rofl_path)
            for k in ("match0","video0","match1","video1"):
                self.fields[k].set(
                    _anchor_field_text(self.dor_flow.anchors[k]))
            self._apply_preset_target_and_exclusions(values)
            self.combined_status.set(
                "同じ試合の確認：OK／"
                +self.combined_state.report.summary()
                +"（プリセット読込後も同じ素材のため確認は有効です。"
                "撮影承認は制作時に取り直します）")
            self._refresh_simple_material()
            return
        self._invalidate_combined(
            "プリセットを読み込んだため、確認し直してください")
        # Replay side: keep roster/scan only for the same ROFL file;
        # a different preset ROFL is registered but not loaded, so
        # verification cannot accidentally reuse the old roster.
        replay_path=values.get("replay","").strip()
        if replay_path and replay_path!=self.replay_flow.rofl_path:
            self.replay_flow.load_rofl(replay_path)
            if getattr(self,"_simple_player_list",None) is not None:
                self._simple_player_list.delete(0,"end")
                self._simple_kill_list.delete(0,"end")
                self._simple_kills=[]
                self._simple_player_note.configure(
                    text="リプレイを読み込むと対象を選べます")
            self.simple_scan_status.set("まだスキャンしていません")
        # Dor side.
        self._preset_manual_ok=False
        if material in ("dor","combined") and matches_dor:
            # Same dor data already loaded: keep it, restore the
            # preset target/exclusions on top.
            self.fields["events_json"].set(self._dor_export_path)
            self._apply_preset_target_and_exclusions(values)
        elif material in ("dor","combined") \
                and values.get("recording","").strip() \
                and str(values.get("dor_total_json","") or "").strip() \
                and str(values.get("dor_clip_json","") or "").strip() \
                and Path(values.get("events_json","").strip()).stem in (
                    "", Path(values["recording"].strip()).stem
                    + ".dor-events",
                    Path(values["recording"].strip()).stem
                    + ".combined-events"):
            # Reload dor recording+JSON from the preset paths; the
            # target/exclusions are restored when the load finishes.
            self._clear_dor_state_for_preset()
            self._pending_preset_restore={
                "target_riot_id":values.get("target_riot_id",""),
                "excluded_event_ids":list(
                    values.get("excluded_event_ids") or [])}
            if self.running or self._dor_loading:
                self._pending_preset_restore=None
                self.dor_status.set(
                    "プリセットを読み込みました。dor.gg録画とJSONを"
                    "読み込み直してください")
                self._refresh_simple_material()
                if material=="combined":
                    self.combined_status.set(
                        "同じ試合の確認：dor.gg録画とJSONとリプレイを"
                        "読み込んで「同じ試合か確認」を押してください")
                return
            self.dor_status.set(
                "プリセットのdor.gg録画とJSONを読み込んでいます…")
            self._start_dor_load(
                Path(values["recording"].strip()),
                Path(str(values["dor_total_json"]).strip()),
                Path(str(values["dor_clip_json"]).strip()))
        elif material in ("dor","combined"):
            self._clear_dor_state_for_preset()
            if material=="dor":
                # Legacy/manual preset: restored anchors run as
                # manual-equivalent (previous behaviour).
                self._preset_manual_ok=True
                self.dor_status.set(
                    "前回の設定を読み込みました"
                    "（時刻合わせは手動アンカー相当です）")
            else:
                self.dor_status.set(
                    "プリセットを読み込みました。dor.gg録画とJSONを"
                    "読み込んでください")
            self.dor_scan_status.set("まだ読み込んでいません")
            self._apply_preset_target_and_exclusions(values)
        else:
            # Replay-only material: dor state must not claim the
            # preset's fields; clear it unless it is the same data.
            if not matches_dor:
                self._clear_dor_state_for_preset()
                self.dor_status.set("まだ読み込んでいません")
                self.dor_scan_status.set("まだ読み込んでいません")
            self._apply_preset_target_and_exclusions(values)
        if material=="combined":
            self.combined_status.set(
                "同じ試合の確認：プリセットを読み込みました。"
                "確認結果は保存されないため、リプレイを読み込んで"
                "「同じ試合か確認」を押してください。"
                "録画だけ／リプレイだけへは自動で切り替えません")
            self.append(
                "プリセット読込：両方使う制作の確認をやり直して"
                "ください（確認結果は保存されません）")
        self._refresh_simple_material()

    def _save_last_preset(self,output):
        """Auto-save the settings of a started production as
        _last.json, so one-click production can reuse them. A save
        failure is logged, never blocks the production itself."""
        try:
            _save_preset_file(
                self.projects_dir/(LAST_PRESET_NAME+".json"),
                self._collect_preset_values(output))
            self._refresh_oneclick_button()
        except (ValueError,OSError) as e:
            self.append(f"前回設定の保存に失敗しました：{e}")

    def _refresh_preset_list(self):
        """Refresh the preset-load combobox from the projects folder."""
        combo=getattr(self,"_preset_combo",None)
        if combo is not None:
            combo["values"]=list_presets(self.projects_dir)

    def _refresh_oneclick_button(self):
        """Enable the one-click button only when a preset exists to
        load (_last.json, or the selected named preset)."""
        btn=getattr(self,"oneclick_btn",None)
        simple_btn=getattr(self,"simple_oneclick_btn",None)
        if btn is None and simple_btn is None:
            return
        source=resolve_one_click_source(self.projects_dir,self.selected_preset.get())
        state="normal" if source is not None else "disabled"
        if btn is not None:
            btn.configure(state=state)
        if simple_btn is not None:
            simple_btn.configure(state=state)
        self.oneclick_status.set("前回の設定で制作できます" if source is not None
                                 else "前回の設定がありません（初回は通常の制作を行ってください）")

    def _save_preset_from_dialog(self):
        """Save the current settings under the typed preset name."""
        name=self.preset_name.get()
        try:
            path=preset_path(self.projects_dir,name)
            _save_preset_file(path,self._collect_preset_values())
        except (ValueError,OSError) as e:
            messagebox.showwarning("プリセット保存",str(e));return
        self.selected_preset.set(path.stem)
        self._refresh_preset_list()
        self._preset_status.set(f"プリセット「{path.stem}」を保存しました")

    def _load_preset_from_dialog(self,dlg):
        """Load the selected preset into the fields. Missing assets
        are emptied with a warning (design section 5.6-1); the rest
        is applied, then the dialog closes."""
        name=self.selected_preset.get().strip()
        if not name:
            messagebox.showwarning("プリセット読込","読込むプリセットを選んでください");return
        try:
            values=_load_preset_file(
                preset_path(self.projects_dir,name))
        except FileNotFoundError:
            messagebox.showwarning("プリセット読込",f"プリセット「{name}」が見つかりません");return
        except (ValueError,OSError) as e:
            messagebox.showwarning("プリセット読込",str(e));return
        values,missing=restore_values(values)
        self._apply_preset_values(values)
        if missing:
            labels={"recording":"実プレイ動画","replay":"リプレイ","music":"楽曲",
                    "reference":"参考動画 / URL","events_json":"スキャンイベント",
                    "dor_total_json":"dor.gg TotalEvents.json",
                    "dor_clip_json":"dor.gg ClipEvents.json"}
            messagebox.showwarning("プリセット読込",
                "次の素材が見つからないため欄を空にしました："+", ".join(labels.get(k,k) for k in missing))
        self._preset_status.set(f"プリセット「{name}」を読込みました")
        dlg.destroy()

    def start_one_click(self):
        """One-click production (design section 5.3): load _last.json
        (or the selected preset), refuse loudly on a missing asset,
        decide the output path with create-only numbering, then run
        the ordinary start() flow -- including the 3D filming
        confirmation dialogs, which are never skipped."""
        if self.running:return
        if self._preview_building:
            messagebox.showwarning("下書きプレビュー","下書きプレビューの作成中です。終わってから制作を開始してください");return
        source=resolve_one_click_source(self.projects_dir,self.selected_preset.get())
        if source is None:
            messagebox.showwarning("ワンクリック制作","前回の設定がありません。先に通常の制作を行ってください");return
        try:
            values=_load_preset_file(source)
        except (ValueError,OSError) as e:
            messagebox.showwarning("ワンクリック制作",str(e));return
        values,missing=restore_values(values)
        if missing:
            labels={"recording":"実プレイ動画","replay":"リプレイ","music":"楽曲",
                    "reference":"参考動画 / URL","events_json":"スキャンイベント",
                    "dor_total_json":"dor.gg TotalEvents.json",
                    "dor_clip_json":"dor.gg ClipEvents.json"}
            messagebox.showwarning("ワンクリック制作",
                "次の素材が見つからないため開始できません："+", ".join(labels.get(k,k) for k in missing));return
        # fix74: file + music only -- pin every other setting
        # to automatic (music section / beat sync / speed /
        # skill emphasis / camera are decided by the app).
        values=apply_file_music_only_defaults(values)
        self._apply_preset_values(values,analyze_music=False)
        self.mode.set(MODE_AUTO)
        self.simple_scene_scope.set("auto")
        self.music_section_auto.set(True)
        self.climax_align.set(True)
        self.multiangle.set(True)
        self.replayonly.set(True)
        try:
            self.effects_state.set_preset("おまかせ")
            self.effects_preset.set(self.effects_state.preset_name)
        except Exception:
            pass
        self.append(AUTO_DIRECTOR_LOG_JA)
        if self.material_source.get()=="combined" \
                and values.get("input_mode","both")=="both" \
                and not (self.combined_state.verified
                         and self.combined_state.is_current(
                             self.dor_flow,self.replay_flow)):
            # Step 5: verification is never stored, so a combined
            # one-click can only run when this session already
            # verified exactly these materials.  Stop and guide to
            # verification instead of falling back to one side.
            messagebox.showwarning(
                "ワンクリック制作",
                "両方使う制作では、同じ試合の確認が終わってから"
                "制作できます（確認結果は保存されません）。\n"
                "dor.gg録画とJSON、リプレイを読み込んで"
                "「同じ試合か確認」を押し、確認が通ってから"
                "もう一度ワンクリック制作を押してください。\n"
                "録画だけ／リプレイだけへは自動で切り替えません")
            self.oneclick_status.set(
                "同じ試合の確認が終わっていません。"
                "確認を通してからワンクリック制作を押してください")
            return
        # Simple mode (design 1.3): a loaded preset must not smuggle
        # 指示する / 部分修正 into the simple flow; force おまかせ.
        if self._is_simple_mode():
            self.mode.set(MODE_AUTO)
        try:
            output=auto_output_path(values["output_dir"],
                                    recording_path=values["recording"],
                                    output_mode=values["output_mode"])
        except (PlanError,ValueError,OSError) as e:
            messagebox.showwarning("ワンクリック制作",str(e));return
        self.fields["output"].set(output)
        self.oneclick_status.set(f"出力先：{output}")
        self.start()

    # ------------------------------------------------------------------
    # 下書きプレビュー (preview-design.md)
    # ------------------------------------------------------------------

    def _preview_project(self):
        """Build the project dict for a draft preview (no output, no
        capture, rule-based direction only). Mirrors start()'s input
        validation and manual-events handling, but never asks for an
        output file or a capture/model confirmation: a preview films
        nothing and starts no model."""
        if not self._ensure_manual_loaded():
            return None
        values = {k: v.get() for k, v in self.fields.items()}
        values["include_deaths"] = self.deaths.get()
        values["scene_scope"] = self.simple_scene_scope.get()
        values["lead_in_sec"] = self.lead_in_sec.get()
        values["lead_out_sec"] = self.lead_out_sec.get()
        values["style_preset"] = self.style_preset.get()
        values["include_assists"] = (
            self.simple_scene_scope.get() == "kill_assist")
        values["auto_clock"] = self.auto_clock.get()
        values["auto_sync"] = self.auto_sync.get()
        values["same_match"] = self.same_match.get()
        values["input_mode"] = self.input_mode.get()
        values["allow_event_scan"] = self.capture_scope.get() != "off"
        values["climax_align"] = self.climax_align.get()
        values["climax_override"] = self.climax_override.get()
        values["music_section_auto"] = self.music_section_auto.get()
        values["encoder_policy"] = self.encoder_policy.get()
        values["output_mode"] = self.output_mode.get()
        values["multiangle"] = self.multiangle.get()
        values["replayonly"] = self.replayonly.get()
        values["hp_bars"] = self.hp_bars.get()
        if not self._apply_simple_sync(values):
            return None
        # Same dor sync decision as production start (design 3.3):
        # the preview must never fall back to OCR/manual anchors when
        # the dor material is active. Preview films nothing, so the
        # capture guard is skipped; offset/producible checks apply.
        dor_state, dor_error = self._apply_dor_sync(values)
        if dor_error:
            messagebox.showwarning("入力不足", dor_error)
            return None
        if dor_state:
            values["allow_event_scan"] = (dor_state == "combined")
            proceed, precheck_error = self._dor_precheck(
                dor_state, for_preview=True)
            if not proceed:
                if precheck_error:
                    messagebox.showwarning("入力不足", precheck_error)
                return None
        try:
            project = project_from_fields(values)
            if dor_state and self.dor_flow.clip_spec() is not None:
                project["dor_clips"] = self.dor_flow.clip_spec()
            if (project.get("input_mode") == "recording_only"
                    and not self.manual_events):
                raise ValueError("録画のみモードでは手動キルが少なくとも1件必要です。先にキル時刻を追加してください")
            if values["auto_sync"] and project.get("input_mode") == "both":
                cached = self.derived_sync.get(values["recording"])
                if cached is not None:
                    project["sync"] = asdict(cached)
                    project["sync_method"] = "AUTO_CLOCK_OCR"
                    project.pop("auto_sync", None)
            if self.manual_events:
                mpath = self.save_manual_events()
                if mpath is None:
                    raise ValueError("手動イベントの保存に失敗したため、プレビューを作成しません")
                project["manual_events_json"] = mpath
        except (ValueError, TypeError) as e:
            messagebox.showwarning("入力不足", str(e))
            return None
        return project

    def _preview_capture_scope(self, project):
        """Effective filming policy the preview timeline should show.

        Mirrors start(): simple combined films おまかせ (auto),
        simple replay-only films all, other simple paths film
        nothing; detailed uses the stored capture scope.  Snapshot
        on the Tk main thread; the worker never reads Tk vars.
        """
        if project.get("input_mode")=="recording_only":
            return "off"
        if self._is_simple_mode():
            if self.material_source.get()=="combined":
                return "auto"
            if project.get("input_mode")=="replay_only":
                return "all"
            return "off"
        scope=self.capture_scope.get()
        return scope if scope in ("off","scan","first","all","auto") \
            else "off"

    def _restore_preview_buttons(self):
        """Undo build_preview's flag/button changes (main thread).

        Best-effort per widget: one failing configure must not stop
        the flag or the remaining buttons from being restored, so
        the GUI can never be left with production permanently
        disabled after a preview failure.  The one-click button
        returns to its preset-dependent state; the play button is
        enabled only when a ready draft actually exists.
        """
        self._preview_building = False
        for name in ("preview_build_btn", "simple_btn"):
            btn = getattr(self, name, None)
            if btn is not None:
                try:
                    btn.configure(state="normal")
                except Exception:
                    pass
        try:
            self._refresh_oneclick_button()
        except Exception:
            btn = getattr(self, "simple_oneclick_btn", None)
            if btn is not None:
                try:
                    btn.configure(state="normal")
                except Exception:
                    pass
        btn = getattr(self, "preview_play_btn", None)
        if btn is not None:
            try:
                ready = self.preview_state.is_ready()
            except Exception:
                ready = False
            try:
                btn.configure(state="normal" if ready else "disabled")
            except Exception:
                pass

    def build_preview(self):
        """Build the draft preview in a worker thread (section 05).

        The worker prepares the plan, shows the timeline + thumbnails
        immediately, then renders the draft video. Results arrive
        through poll() so the GUI stays responsive. While a draft is
        building, production start is disabled (CPU contention); while
        a production runs, this button is disabled.

        Any failure before the worker is running -- project
        building, snapshots, draft cleanup, button updates, or the
        thread start itself -- restores the building flag and every
        button and is reported in the status line / log instead of
        leaving the GUI stuck disabled (or crashing on a widget
        that no longer exists)."""
        if self.running or self._preview_building:
            return
        try:
            project = self._preview_project()
            if project is None:
                return
            # Snapshot the unchecked kills on the Tk main thread, using
            # exactly the same simple/detailed decision as production
            # start. The worker must not read the edit-mode var or the
            # checkbox state after the user has moved on.
            excluded = kill_exclude_event_ids(self._active_kill_flow(),
                                              self._is_simple_mode())
            capture_scope = self._preview_capture_scope(project)
            # Snapshot direction/effects on the Tk main thread; the
            # worker must not read Tk vars after the user has moved on.
            direction_snapshot = {
                "instruction": self.instruction.get(),
                "preset": self.preset.get(),
                "effects": dict(self.effects_state.effects_dict()),
                "callout": False,  # fix59 B: kill text abolished
                "effects_auto": self.effects_state.is_auto,
            }
            # A rebuild discards the previous draft: its plan is stale now.
            self._cleanup_preview_draft()
            self.stop_preview(silent=True)
            self._preview_building = True
            self.preview_build_btn.configure(state="disabled")
            self.simple_btn.configure(state="disabled")
            self.simple_oneclick_btn.configure(state="disabled")
            self.preview_play_btn.configure(state="disabled")
            self.preview_status.set("下書きプレビュー：計画を作成中…")
            self._set_production_progress(0,"下書きプレビュー準備中")

            def worker():
                try:
                    self._preview_worker(project, excluded, capture_scope,
                                         direction_snapshot)
                except Exception as e:
                    self.messages.put(("preview_failed", str(e)))
            threading.Thread(target=worker, daemon=True).start()
        except Exception as e:
            self._restore_preview_buttons()
            msg = f"下書きプレビューの作成に失敗しました：{e}"
            try:
                self.preview_status.set(msg)
            except Exception:
                pass
            try:
                self.append(msg)
            except Exception:
                pass

    def _preview_worker(self, project, exclude_event_ids=None,
                        capture_scope="off", direction_snapshot=None):
        """Draft-preview worker (no tkinter use here)."""
        from . import media
        from .direction import choose_direction
        root = None
        try:
            _video, _music, plan, _ffmpeg, _ffprobe, _start = (
                prepare_preview_plan(
                    project, exclude_event_ids,
                    progress=lambda s: self.messages.put(("progress", s))))
            model = timeline_model(plan, capture_scope=capture_scope)
            # Rule-based direction only: the preview must never wait
            # on an Ollama call.  The snapshot is taken by
            # build_preview on the main thread; when it is missing
            # (direct/headless callers) fall back to the fresh-GUI
            # defaults -- never read Tk vars or effects_state here,
            # this runs in the worker thread.
            snap = {
                "instruction": "",
                "preset": "auto",
                "effects": {},
                "callout": False,
                "effects_auto": True,
            }
            if direction_snapshot:
                snap.update(direction_snapshot)
            style, _info = choose_direction(snap["instruction"],
                                            snap["preset"], model=None)
            # Section 07 effects apply to the draft too (the same
            # effect_filter renders it), so the preview shows what the
            # final export will look like.  Step 4 おまかせ uses the
            # exact styles_for_plan calculation production uses.
            styles, _judgment = styles_for_plan(
                plan, style, effects=snap["effects"],
                callout=snap["callout"],
                effects_auto=snap["effects_auto"])
            assets = _fingerprints(project)
            key = draft_key(plan, styles, assets,
                            project.get("output_mode", "horizontal"))
            self.messages.put(("preview_plan", (plan, model, key)))
            if project.get("input_mode") == "replay_only":
                # Timeline-only in v1: no recording to draw a draft
                # from before filming.
                self.messages.put(("preview_no_draft",
                    "リプレイモードの下書き動画には3D撮影が必要です。"
                    "先に撮影するか、タイムラインで確認してください"))
                return
            root = Path(tempfile.mkdtemp(prefix=DRAFT_PREFIX))
            ffmpeg, _ffprobe = media.tools(prefer_nvenc=False)
            thumbs = {}
            for shot in plan["shots"]:
                dst = root / f"thumb-{shot['shot_id']}.png"
                try:
                    shot_thumbnail(project["recording"], shot, dst, ffmpeg)
                    thumbs[shot["shot_id"]] = str(dst)
                except Exception:
                    # A missing thumbnail must not block the draft.
                    continue
            self.messages.put(("preview_thumbnails", thumbs))
            result = build_draft(project, plan, styles, root=root,
                                 output_mode=project.get("output_mode", "horizontal"),
                                 progress=lambda s: self.messages.put(
                                     ("preview_progress", s)))
            self.messages.put(("preview_ready", result))
        except Exception as e:
            if root is not None:
                discard_draft(root)
            self.messages.put(("preview_failed", str(e)))

    def _mark_preview_stale(self):
        """The plan changed: the current draft (if any) is stale.

        Deletes the stale draft file so it can never be played by
        mistake, disables playback, and shows the rebuild notice. A
        draft that is still building is marked stale too; its result
        is discarded when it arrives (see poll "preview_ready")."""
        old = self.preview_state.mark_stale()
        if old:
            try:
                p = Path(old)
                if p.is_file():
                    p.unlink()
                discard_draft(p.parent)
            except OSError:
                pass
            self._preview_root = None
            self.preview_status.set("下書きプレビュー：古いプレビューです — 作り直してください")
            self.preview_play_btn.configure(state="disabled")
            self.preview_stop_btn.configure(state="disabled")
            self._refresh_preview_window()

    def _cleanup_preview_draft(self):
        """Discard the current draft entirely (rebuild / close)."""
        old = self.preview_state.clear()
        if old:
            try:
                p = Path(old)
                if p.is_file():
                    p.unlink()
            except OSError:
                pass
        if self._preview_root:
            discard_draft(self._preview_root)
            self._preview_root = None
        self.preview_thumbs = {}
        self.preview_thumb_images = {}

    def open_preview_window(self):
        """Show the preview (timeline + thumbnails) in its own window."""
        if self.preview_window is not None and self.preview_window.winfo_exists():
            self.preview_window.lift()
            self._refresh_preview_window()
            return
        win = tk.Toplevel(self.root)
        win.title("プレビュー（下書き）")
        win.geometry("980x560")
        self.preview_window = win
        win.protocol("WM_DELETE_WINDOW", self._close_preview_window)
        frame = ttk.Frame(win, padding=10)
        frame.pack(fill="both", expand=True)
        self._preview_info_label = ttk.Label(frame, textvariable=self.preview_info,
                                             wraplength=940)
        self._preview_info_label.pack(anchor="w")
        self._preview_stale_label = ttk.Label(frame, text="", foreground="red")
        self._preview_stale_label.pack(anchor="w")
        ttk.Label(frame, text="タイムライン（横軸：出力動画の時間／緑＝3D撮影予定、灰色＝録画）").pack(anchor="w", pady=(6, 0))
        self._preview_canvas = tk.Canvas(frame, width=940, height=110, bg="white")
        self._preview_canvas.pack(fill="x", pady=(2, 0))
        self._preview_canvas.bind("<Button-1>", self._on_preview_canvas_click)
        ttk.Label(frame, text="ショット（キルの瞬間のフレーム）").pack(anchor="w", pady=(6, 0))
        self._preview_thumb_frame = ttk.Frame(frame)
        self._preview_thumb_frame.pack(fill="x")
        self._preview_big_label = ttk.Label(frame, text="ショットを選択してください")
        self._preview_big_label.pack(anchor="w", pady=(6, 0))
        self._preview_shot_label = ttk.Label(frame, text="", wraplength=940)
        self._preview_shot_label.pack(anchor="w")
        btns = ttk.Frame(frame)
        btns.pack(fill="x", pady=(8, 0))
        ttk.Button(btns, text="再生", command=self.play_preview).pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="停止", command=self.stop_preview).pack(side="left", padx=(0, 6))
        ttk.Label(btns, text="動画は別ウィンドウ（ffplay）で再生します。Space＝一時停止、←／→＝5秒移動、q＝閉じる").pack(side="left")
        self._refresh_preview_window()

    def _close_preview_window(self):
        if self.preview_window is not None:
            try:
                self.preview_window.destroy()
            except tk.TclError:
                pass
        self.preview_window = None

    def _refresh_preview_window(self):
        """Redraw the preview window from the current timeline / thumbs /
        state. No-op when the window is closed (it re-renders on open)."""
        if self.preview_window is None or not self.preview_window.winfo_exists():
            return
        model = self.preview_timeline
        if self.preview_state.is_stale():
            self._preview_stale_label.configure(text="古いプレビューです — 作り直してください")
        else:
            self._preview_stale_label.configure(text="")
        if model is None:
            self.preview_info.set("まず「プレビューを作る」を押してください")
            return
        duration = model["duration_seconds"]
        self.preview_info.set(
            f"下書きプレビュー：{len(model['shots'])}ショット・{duration:.1f}秒・"
            "960×540・60fps・音声付き（ルール演出で表示）／"
            +model.get("capture_summary",""))
        canvas = self._preview_canvas
        canvas.delete("all")
        width = 940
        scale = width / duration if duration > 0 else 0
        for band in model["shots"]:
            x0 = band["start_seconds"] * scale
            x1 = band["end_seconds"] * scale
            selected = band["shot_id"] == self._preview_selected
            canvas.create_rectangle(x0, 20, x1, 70,
                                    fill="#cfe8ff" if selected else "#e8e8e8",
                                    outline="#444444")
            # Planned 3D-camera ranges in green over the recording
            # band (step 2); the protected kill moment stays grey.
            for range_start, range_end in \
                    band.get("capture_range_seconds") or []:
                canvas.create_rectangle(range_start * scale, 20,
                                        range_end * scale, 70,
                                        fill="#8fd18b", outline="#2e7d32")
            canvas.create_text((x0 + x1) / 2, 45,
                               text=f"{band['shot_id']}\n{band['length_seconds']:.1f}秒・キル{band['kill_count']}")
        for beat in model["beat_seconds"]:
            x = beat * scale
            canvas.create_line(x, 70, x, 82, fill="#888888")
        for mark in model["kill_marks"]:
            x = mark["output_seconds"] * scale
            color = "#d02020" if mark["role"] == "kill" else "#e0a020"
            canvas.create_oval(x - 4, 86, x + 4, 94, fill=color, outline=color)
        climax_mark = model.get("climax")
        if climax_mark:
            # Climax section as a yellow strip above the shot bands,
            # drop as a red line through the whole timeline.
            cs = climax_mark.get("climax_start_seconds")
            ce = climax_mark.get("climax_end_seconds")
            if cs is not None and ce is not None:
                canvas.create_rectangle(cs * scale, 8, ce * scale, 18,
                                        fill="#ffe08a", outline="#d0a020")
                if (ce - cs) * scale > 40:
                    canvas.create_text((cs + ce) / 2 * scale, 13,
                                       text="盛り上がり", font=("", 8))
            drop = climax_mark.get("drop_seconds")
            if drop is not None:
                x = drop * scale
                canvas.create_line(x, 8, x, 94, fill="red", width=2)
                canvas.create_text(min(x + 4, width - 30), 6, anchor="w",
                                   text="ドロップ", fill="red", font=("", 8))
        for widget in self._preview_thumb_frame.winfo_children():
            widget.destroy()
        for band in model["shots"]:
            sid = band["shot_id"]
            path = self.preview_thumbs.get(sid)
            img = None
            if path and os.path.exists(path):
                try:
                    img = tk.PhotoImage(file=path)
                except tk.TclError:
                    img = None
            if img is not None:
                self.preview_thumb_images[sid] = img
                label = ttk.Label(self._preview_thumb_frame, image=img)
            else:
                label = ttk.Label(self._preview_thumb_frame,
                                  text=f"{sid}\n（サムネイルなし）")
            label.pack(side="left", padx=(0, 4))
            label.bind("<Button-1>", lambda e, s=sid: self._select_preview_shot(s))
        self._show_preview_shot()

    def _on_preview_canvas_click(self, event):
        model = self.preview_timeline
        if not model or model["duration_seconds"] <= 0:
            return
        t = event.x / 940.0 * model["duration_seconds"]
        for band in model["shots"]:
            if band["start_seconds"] <= t < band["end_seconds"]:
                self._select_preview_shot(band["shot_id"])
                return

    def _select_preview_shot(self, shot_id):
        self._preview_selected = shot_id
        self._refresh_preview_window()

    def _show_preview_shot(self):
        if self._preview_selected is None:
            return
        for band in (self.preview_timeline or {}).get("shots", []):
            if band["shot_id"] == self._preview_selected:
                if band.get("capture_planned"):
                    capture_text="3D撮影予定（緑の区間）"
                elif band.get("capture_reason"):
                    capture_text=f"録画映像のまま（{band['capture_reason']}）"
                else:
                    capture_text="録画映像"
                self._preview_shot_label.configure(
                    text=f"{band['shot_id']}：{band['start_seconds']:.2f}〜{band['end_seconds']:.2f}秒・"
                         f"長さ{band['length_seconds']:.2f}秒・キル{band['kill_count']}件・"
                         f"イベント{band['event_count']}件・{capture_text}")
                img = self.preview_thumb_images.get(band["shot_id"])
                if img is not None:
                    self._preview_big_label.configure(image=img, text="")
                else:
                    self._preview_big_label.configure(image="", text=f"{band['shot_id']}（サムネイルなし）")
                return

    def play_preview(self):
        """Play the draft in a separate ffplay window (from the selected
        shot when one is selected, else from the start). Falls back to
        the OS default player when ffplay is missing."""
        if not self.preview_state.is_ready():
            messagebox.showwarning("下書きプレビュー",
                "再生できる下書きがありません。先に「プレビューを作る」を押してください")
            return
        self.stop_preview(silent=True)
        start = 0.
        for band in (self.preview_timeline or {}).get("shots", []):
            if band["shot_id"] == self._preview_selected:
                start = band["start_seconds"]
                break
        ffplay = find_ffplay()
        if ffplay is None:
            try:
                open_with_default_player(self.preview_state.draft_path)
            except Exception as e:
                messagebox.showwarning("下書きプレビュー", f"下書きを開けませんでした：{e}")
                return
            self.preview_status.set("ffplay が見つからないため、既定のプレイヤーで下書きを開きます")
            return
        try:
            self._ffplay_proc = play_draft(self.preview_state.draft_path, ffplay, start=start)
        except Exception as e:
            messagebox.showwarning("下書きプレビュー", str(e))
            return
        self.preview_stop_btn.configure(state="normal")
        self.preview_status.set("下書きプレビュー：再生中（Space＝一時停止、←／→＝5秒移動、q＝閉じる）")

    def stop_preview(self, silent=False):
        proc = self._ffplay_proc
        self._ffplay_proc = None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        self.preview_stop_btn.configure(state="disabled")
        if not silent and self.preview_state.is_ready():
            self.preview_status.set("下書きプレビュー：再生できます")

    def append(self,msg):
        self.log.configure(state="normal");self.log.insert("end",msg+"\n");self.log.see("end");self.log.configure(state="disabled")

    def _set_production_progress(self,percent,label):
        """Update the always-visible encode progress bar (main thread)."""
        try:
            value=max(0.,min(100.,float(percent)))
        except (TypeError,ValueError):
            value=0.
        # The bar never runs backwards within one job; a new job
        # resets it explicitly through _launch/build_preview.
        if value<self.production_progress_value.get() and value!=0:
            value=self.production_progress_value.get()
        self.production_progress_value.set(value)
        self.production_progress_label.set(
            f"制作進捗 {value:.0f}%｜{label}")
        return value

    def _handle_progress_message(self,data):
        """Consume a percentage progress message; True when handled.

        Production/draft encodes report through the existing string
        progress protocol as "制作進捗 NN%｜label" (see
        media.encode_progress_message). Those update the bar and the
        status line without flooding the log; every other message
        keeps the previous status+log behaviour.
        """
        if not isinstance(data,str):
            return False
        match=re.fullmatch(r"制作進捗 (\d+)%｜(.+)",data)
        if not match:
            return False
        percent=int(match.group(1));label=match.group(2)
        value=self._set_production_progress(percent,label)
        self.status.set(f"{label}（{value:.0f}%）")
        return True

    def _log_poll_error(self, context, error):
        """Record a poll() failure in the log / status (best effort).

        Each sink is guarded separately: a broken log widget must
        not hide the status update, and neither may stop poll().
        """
        msg = f"内部処理でエラーが起きました（{context}）：{error}"
        try:
            self.append(msg)
        except Exception:
            pass
        try:
            self.status.set(msg)
        except Exception:
            pass

    def poll(self):
        """Drain worker messages; never let one bad message kill us.

        Each message is handled in its own try/except: a handler
        exception is logged and the next message is still
        processed.  queue.Empty is the normal end of the drain.
        The ffplay-exit check is guarded the same way, and the
        next poll is re-registered in a finally block so the
        async loop survives any of the above.
        """
        try:
            while True:
                try:
                    message = self.messages.get_nowait()
                except queue.Empty:
                    break
                tag = "?"
                try:
                    tag, data = message
                    self._handle_poll_message(tag, data)
                except Exception as e:
                    self._log_poll_error(f"メッセージ {tag}", e)
        except Exception as e:
            self._log_poll_error("メッセージ受信", e)
        finally:
            try:
                # Notice when the user closes the ffplay window.
                if self._ffplay_proc is not None \
                        and self._ffplay_proc.poll() is not None:
                    self._ffplay_proc = None
                    self.preview_stop_btn.configure(state="disabled")
                    if self.preview_state.is_ready():
                        self.preview_status.set("再生が終了しました")
            except Exception as e:
                self._log_poll_error("プレビュー再生の確認", e)
            finally:
                self.root.after(150, self.poll)

    def _handle_poll_message(self, tag, data):
        """Handle one worker message (main thread; may raise).

        poll() isolates exceptions per message, so handlers here
        do not need their own blanket try/except.
        """
        if tag=="progress":
            if not self._handle_progress_message(data):
                self.status.set(data);self.append(data)
                phase=phase_label_for_message(data)
                if phase:
                    self.phase_label.set(phase)
                if "ローカルAI演出判断" in str(data):
                    self.refresh_ai_badge()
        elif tag=="beat_setup_progress":
            self.append(data)
        elif tag=="beat_setup_done":
            ok,error=data
            self._beat_setup_running=False
            if ok:
                self._beat_last_used=None
                self.append("Beat This!の導入が完了しました。"
                            "次の制作から音ハメに使います")
            else:
                self.append(f"Beat This!の導入に失敗しました：{error}")
                self.append("従来推定で制作できます。"
                            "ボタンでもう一度試せます")
            self._refresh_beat_engine()
        elif tag=="sync_detected":
            self._detecting=False
            pass
            self._show_derived_sync(data)
            # A new sync changes the plan: the draft is stale.
            self._mark_preview_stale()
        elif tag=="sync_failed":
            self._detecting=False
            pass
            msg=f"自動同期に失敗しました：{data}。手動アンカー（試合の時刻と録画の時刻の対応）を入力してください"
            self.sync_status.set(msg);self.append(msg)
            messagebox.showwarning("自動同期",msg)
            self._show_simple_sync_fail(data)
        elif tag=="climax_detected":
            self._climax_detecting=False
            pass
            self._show_climax(*data)
            # A climax result is display-only here; the plan
            # detects on its own selected section, so the draft
            # is not marked stale.
        elif tag=="climax_failed":
            self._climax_detecting=False
            pass
            error,auto=(data if isinstance(data,tuple)
                        else (data,False))
            msg=f"盛り上がり・BPM・ビートの検出に失敗しました：{error}"
            self.climax_status.set(msg)
            self.beat_status.set("BPM・ビート：検出できませんでした")
            self.music_auto_status.set(
                msg+"（制作開始時に再確認します）")
            self.append(msg)
            if not auto:
                messagebox.showwarning("盛り上がり・BPM",msg)
        elif tag=="replay_players":
            players,warning,method,rofl=data
            self._replay_loading=False
            self.replay_flow.set_players(players,warning)
            self._simple_player_list.delete(0,"end")
            for player in players:
                self._simple_player_list.insert("end",player.label())
            self.simple_status.set(f"リプレイを読み込みました（{method}）：{Path(rofl).name}／{len(players)}人")
            self._simple_player_note.configure(text=warning or "対象を1人クリックして選んでください")
            self.append(f"リプレイを読み込みました（{method}）：{rofl}／{len(players)}人")
            if warning:
                self.append(warning)
            self._after_replay_players()
        elif tag=="replay_auto_loaded":
            players,warning,basis,rofl=data
            self._replay_loading=False
            self._invalidate_combined(
                "リプレイが変わったため、確認し直してください")
            self.replay_flow.load_rofl(Path(rofl))
            self.fields["replay"].set(rofl)
            self.replay_flow.set_players(players,warning)
            self._simple_player_list.delete(0,"end")
            for player in players:
                self._simple_player_list.insert(
                    "end",player.label())
            msg=(f"起動中のリプレイを自動で読み取りました"
                 f"（{basis}）：{Path(rofl).name}／{len(players)}人")
            self.simple_status.set(msg)
            self.append(msg)
            self._after_replay_players()
        elif tag=="replay_auto_candidate":
            self._replay_loading=False
            msg=("起動中のリプレイが見つからなかったため、"
                 f"最新のリプレイを読み込みます：{Path(data).name}")
            self.simple_status.set(msg)
            self.append(msg)
            self._start_rofl_load(Path(data))
        elif tag=="replay_auto_none":
            self._replay_loading=False
            msg=("起動中のリプレイも、リプレイフォルダの"
                 ".roflも見つかりませんでした。"
                 "LoLクライアントでリプレイを再生するか、"
                 "「選択」で.roflを選んでください")
            self.simple_status.set(msg)
            self.append(msg)
        elif tag=="replay_failed":
            self._replay_loading=False
            self.simple_status.set(f"リプレイを読み込めませんでした：{data}")
            self.append(f"リプレイを読み込めませんでした：{data}")
            messagebox.showwarning("リプレイの読み込み",f"リプレイを読み込めませんでした：{data}")
        elif tag=="diag_progress":
            self.simple_status.set(f"録画診断: {data}")
            self.append(f"録画診断: {data}")
        elif tag=="diag_done":
            msg=(data.get("summary_ja") or "録画診断が終わりました")
            self.simple_status.set(msg)
            self.append(msg+f"（{data.get('json_path','')}）")
        elif tag=="diag_failed":
            self.simple_status.set(f"録画診断に失敗しました：{data}")
            self.append(f"録画診断に失敗しました：{data}")
        elif tag=="scan_progress":
            pct,cur,length,_n_events,n_kills=data
            self.simple_scan_status.set(
                f"スキャン中… {pct:.0f}%（{int(cur//60):02d}:{cur%60:04.1f} / "
                f"{int(length//60):02d}:{length%60:04.1f}・キル {n_kills}件）")
        elif tag=="scan_done":
            self._scanning=False
            self._simple_scan_btn.configure(state="normal")
            self._simple_scan_stop_btn.configure(state="disabled")
            try:
                self._finish_scan(data)
            except PlanError as e:
                self.simple_scan_status.set(str(e))
                self.append(str(e))
                messagebox.showwarning("スキャン",str(e))
        elif tag=="scan_failed":
            self._scanning=False
            self._simple_scan_btn.configure(state="normal")
            self._simple_scan_stop_btn.configure(state="disabled")
            self.simple_scan_status.set(f"スキャンに失敗しました：{data}")
            self.append(f"スキャンに失敗しました：{data}")
            messagebox.showwarning("スキャン",str(data))
        elif tag=="dor_loaded":
            self._dor_loading=False
            flow,export_path=data
            self._finish_dor_load(flow,export_path)
        elif tag=="dor_failed":
            self._dor_loading=False
            self._pending_preset_restore=None
            self.dor_status.set(
                f"dor.gg録画とJSONを読み込めませんでした：{data}")
            self.append(
                f"dor.gg録画とJSONを読み込めませんでした：{data}")
            messagebox.showwarning(
                "dor.gg読み込み",
                f"dor.gg録画とJSONを読み込めませんでした：{data}")
        elif tag=="preview_plan":
            plan, model, key = data
            self._apply_music_section(plan)
            self._show_plan_beats(plan)
            self._show_shot_plan(plan)
            self.preview_state.set_building(plan, key)
            self.preview_timeline = model
            self._preview_selected = model["shots"][0]["shot_id"] if model["shots"] else None
            self.preview_status.set("下書きプレビュー：タイムラインを表示中（下書き描画中）")
            self._refresh_preview_window()
        elif tag=="preview_thumbnails":
            self.preview_thumbs = data
            self._refresh_preview_window()
        elif tag=="ai_badge":
            self._apply_ai_badge(*data)
        elif tag=="preview_progress":
            if self._handle_progress_message(data):
                self.preview_status.set(
                    f"下書きプレビュー：{self.production_progress_label.get()}")
            else:
                self.preview_status.set(data)
        elif tag=="preview_ready":
            self._preview_building=False
            self.simple_btn.configure(state="normal")
            self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
            if self.preview_state.state == "building":
                self._preview_root = data["root"]
                self.preview_state.set_ready(data["draft_path"])
                qa = data["qa"]
                self._set_production_progress(100,"下書きプレビュー完成")
                self.preview_status.set(f"下書きプレビュー：再生できます（{qa.get('width', 960)}×{qa.get('height', 540)}・60fps・{qa.get('video_seconds', 0):.1f}秒）")
                self.preview_play_btn.configure(state="normal")
            else:
                # Became stale while building: discard the fresh draft.
                discard_draft(data["root"])
                self.preview_status.set("下書きプレビュー：古いプレビューです — 作り直してください")
            self._refresh_preview_window()
        elif tag=="preview_failed":
            self._preview_building=False
            self.simple_btn.configure(state="normal")
            self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
            self.preview_state.clear()
            self.production_progress_label.set(
                f"制作進捗 {self.production_progress_value.get():.0f}%｜下書きプレビュー停止")
            self.preview_status.set(f"下書きプレビューの作成に失敗しました：{data}")
            self.append(f"下書きプレビューの作成に失敗しました：{data}")
            self._refresh_preview_window()
        elif tag=="preview_no_draft":
            self._preview_building=False
            self.simple_btn.configure(state="normal")
            self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
            self.production_progress_label.set(
                f"制作進捗 {self.production_progress_value.get():.0f}%｜タイムラインのみ")
            self.preview_status.set(data + "（タイムラインで確認してください）")
            self._refresh_preview_window()
        else:
            self.running=False;self.simple_btn.configure(state="normal");pass
            self.simple_cancel_btn.configure(state="disabled")
            self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
            if tag=="result":
                self.result=data
                self._set_production_progress(100,"制作完了")
                self._apply_music_section(data.get("plan"))
                self._show_plan_beats(data.get("plan"))
                self._show_shot_plan(data.get("plan"))
                self.refresh_ai_badge()
                capture=data["qa"].get("captured_shots",0)
                self.status.set(f"MP4・客観QA PASS / 3D撮影 {capture}件 / 実機目視の正式受入は未実施")
                enc=data["qa"].get("video_encoder","libx264")
                reason=data["qa"].get("encoder_probe_reason","")
                if enc=="h264_nvenc":
                    self.encoder_status.set("エンコーダ：NVENC で書き出しました")
                elif data["qa"].get("encoder_fallback_segments"):
                    self.encoder_status.set("エンコーダ：NVENC が使えなかったため libx264 で書き出しました"
                                            +(f"（{reason}）" if reason else ""))
                else:
                    self.encoder_status.set("エンコーダ：libx264 で書き出しました"
                                            +(f"（{reason}）" if reason else ""))
                self.append(json.dumps(data["qa"],ensure_ascii=False,indent=2))
                # fix59 C: primary output is the replayonly
                # version in combined filming (no plain mixed
                # MP4); say which file is the main one.
                if data.get("output"):
                    self.append("主出力: "+data["output"])
                phase=data.get("phase_seconds") or {}
                if phase.get("total_seconds") is not None:
                    self.append(
                        f"所要時間 合計 {phase['total_seconds']:.1f}秒"
                        + "".join(
                            f"／{label} {phase[key]:.1f}秒"
                            for key,label in (
                                ("prepare_seconds","計画"),
                                ("music_analysis_seconds","ビート解析"),
                                ("capture_seconds","撮影"),
                                ("multiangle_render_seconds",
                                 "複数視点版"),
                                ("replayonly_render_seconds",
                                 "リプレイのみ版"))
                            if phase.get(key) is not None))
                self.append("制作履歴: "+data["manifest"])
                # Shorts: the vertical file (and its manifest)
                # when the production rendered one; the 60s
                # warning when the vertical cut is longer than
                # a Short (design section 4.3).
                if data.get("shorts_output"):
                    self.append("縦版（Shorts）: "+data["shorts_output"])
                    self.append("縦版の制作履歴: "+data["shorts_manifest"])
                    if data.get("shorts_qa",{}).get("shorts_over_60s"):
                        self.append("60秒を超えています。Shorts に上げる場合は分割が必要です")
                elif data["qa"].get("shorts_over_60s"):
                    self.append("60秒を超えています。Shorts に上げる場合は分割が必要です")
                if data.get("multiangle_output"):
                    self.append("複数視点版: "+data["multiangle_output"])
                    self.append("複数視点版の制作履歴: "
                                +data["multiangle_manifest"])
                elif data.get("multiangle_error"):
                    self.append("複数視点版は作れませんでした: "
                                +str(data["multiangle_error"]))
                if data.get("replayonly_output"):
                    self.append("リプレイのみ版: "+data["replayonly_output"])
                    self.append("リプレイのみ版の制作履歴: "
                                +data["replayonly_manifest"])
                elif data.get("replayonly_error"):
                    self.append("リプレイのみ版は作れませんでした: "
                                +str(data["replayonly_error"]))
                if data["qa"].get("freeze_candidate_shots"):
                    self.append("停止画候補の目視確認が必要です。")
                self.append("実際のLoL映像の芸術品質・対象追従の正式受入は別工程です。")
                # A production changed the plan: the draft is stale.
                self._mark_preview_stale()
            else:
                self.status.set("HOLD: 出力未確定");self.append(data)
                self.production_progress_label.set(
                    f"制作進捗 {self.production_progress_value.get():.0f}%｜制作停止（HOLD）")
                # Auto-sync failed at production time (design 5.3):
                # in simple mode, show the way to manual anchors.
                if "自動同期に失敗しました" in str(data):
                    self._show_simple_sync_fail(str(data))
    def save_result(self):
        if self.result is None or self.running:return
        v=filedialog.asksaveasfilename(defaultextension=".json",filetypes=[("JSON","*.json")],confirmoverwrite=False)
        if v:
            try:
                with open(v,"x",encoding="utf-8") as f:json.dump(self.result,f,ensure_ascii=False,allow_nan=False,indent=2)
            except (OSError,ValueError) as e:messagebox.showerror("保存HOLD",str(e))
    def close(self):
        if self.running:
            messagebox.showinfo("制作中","制作終了を待ってから閉じてください。");return
        self._scan_stop.set()
        self.stop_preview(silent=True)
        self._cleanup_preview_draft()
        self.root.destroy()


def main():
    root=tk.Tk();Studio(root);root.mainloop()
