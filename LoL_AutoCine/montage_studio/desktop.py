"""Independent Japanese preview UI; no legacy UI, Task or replay API changes."""
from __future__ import annotations

import json
import os
import queue
import shutil
import tempfile
import threading
import tkinter as tk
from dataclasses import asdict
from pathlib import Path
from tkinter import filedialog, ttk, messagebox, simpledialog

from .climax import ClimaxState, MusicSectionState, detect_file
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
                        revision_range, with_effects)
from .oneclick import (LAST_PRESET_NAME, MODE_AUTO, MODE_INSTRUCTED,
                       MODE_LABELS, MODE_PARTIAL, MODES, PRESETS_DIRNAME,
                       instruction_for_mode, list_presets, load_preset,
                       mode_allows_production, one_click_output_path,
                       preset_path, resolve_one_click_source, restore_values,
                       save_preset)
from .planner import PlanError

# Effect presets (design section 3.4): named "effects" dicts. These
# live on the desktop side, not in direction.py. "既定" is the current
# output only; "キル強調" and "シネマ強め" use Trial's default
# strengths. Individual toggles override a preset (the display then
# reads "カスタム").
EFFECT_PRESETS = {
    "既定": {},
    "キル強調": {"flash": 0.55, "chroma_leak": 0.35, "zoom_blur": 0.25, "glitch": 0.3},
    "シネマ強め": {"vignette_fx": 0.2, "glint": 0.25, "focus_blur": 0.2,
                  "vr_light_leak": 0.25, "grain": 0.15, "bars": 0.06},
}
EFFECT_LABELS = {
    "motion_camera": "モーションカメラ", "radial_blur": "放射ブラー",
    "zoom_blur": "ズームブラー", "glitch": "グリッチ",
    "chroma_leak": "色収差", "flash": "フラッシュ",
    "focus_blur": "フォーカスブラー", "vignette_fx": "ビネット",
    "glint": "グリント", "vr_light_leak": "光漏れ",
    "grain": "グレイン", "bars": "シネマバー",
}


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
    project={"schema":"AC_MONTAGE_PROJECT_V1",
        **{k:values.get(k,"").strip() for k in ("recording","music","events_json")},
        "player_aliases":[x.strip() for x in values["aliases"].split(",") if x.strip()],
        "music_start":float(values.get("music_start") or 0),
        "preferences":{"include_deaths":bool(values.get("include_deaths",False))},
        "input_mode":input_mode}
    if input_mode in ("recording_only","replay_only"):
        # No sync keys in either new mode: prepare() builds the identity
        # sync. Any sync checkboxes left on from another mode are
        # ignored here, never passed through.
        pass
    elif values.get("auto_sync"):
        if not values.get("same_match"):
            raise ValueError("同じ試合の連続録画であることを確認してください")
        project["auto_sync"]=True
    elif values.get("auto_clock"):
        if not values.get("same_match"):
            raise ValueError("同じ試合の連続録画であることを確認してください")
        project["clock_ocr"]={"roi":[float(x.strip()) for x in values.get("clock_roi","").split(",")],
                              "continuous_same_match":True}
        if values.get("clock_start","").strip():project["clock_ocr"]["start"]=float(values["clock_start"])
        if values.get("clock_end","").strip():project["clock_ocr"]["end"]=float(values["clock_end"])
    else:
        project["sync"]={k:float(values[k]) for k in ("match0","video0","match1","video1")}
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
    # Project preset (one-click, design section 5.2): the name of the
    # preset the values came from, recorded in the manifest only.
    # produce() never uses it; it is not fingerprinted and does not
    # affect the cache key.
    project["project_preset"]=str(values.get("project_preset","") or "")
    return project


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
        self.model=tk.StringVar(value="")
        self.input_mode=tk.StringVar(value="both")
        self.capture_scope=tk.StringVar(value="off")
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
        self.climax_state=ClimaxState()
        self._climax_detecting=False
        self.climax_canvas=None
        self.encoder_policy=tk.StringVar(value="auto")
        self.encoder_status=tk.StringVar(value="")
        self.output_mode=tk.StringVar(value="horizontal")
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
        # Music-section auto-selection (section 06). Default OFF. The
        # state object is the headless-testable logic (status text,
        # fill guard, edit-turns-off); the BooleanVar is the checkbox.
        self.music_section_auto=tk.BooleanVar(value=False)
        self.music_section_status=tk.StringVar(value=MusicSectionState.MANUAL_STATUS)
        self.music_section_state=MusicSectionState()
        for key in ("music_start","music_duration"):
            self.fields[key].trace_add("write",self._on_music_field_edited)
        self.preview_window=None
        self.preview_timeline=None
        self.preview_thumbs={}
        self.preview_thumb_images={}
        self._preview_selected=None
        self._preview_building=False
        self._ffplay_proc=None
        self._preview_root=None
        p=ttk.Frame(root,padding=(18,12));p.pack(fill="both",expand=True)
        ttk.Label(p,text="Montage Studio",font=("Segoe UI",22,"bold")).pack(anchor="w")
        ttk.Label(p,text="Montage制作 · 1080p / 60FPS · ローカル処理").pack(anchor="w",pady=(0,8))
        ttk.Label(p,text="制作候補版：録画編集・任意の3D撮影・区間修正。実機未検証の撮影は本人の事前確認が必要です。",
                  wraplength=740).pack(anchor="w",pady=(0,8))
        files=ttk.LabelFrame(p,text="01   素材登録",padding=8);files.pack(fill="x")
        ttk.Label(files,text="制作モード").grid(row=0,column=0,sticky="w",pady=2)
        mode_frame=ttk.Frame(files);mode_frame.grid(row=0,column=1,columnspan=2,sticky="w",pady=2)
        for value,label in (("both","両方"),("recording_only","録画のみ"),
                            ("replay_only","リプレイのみ")):
            ttk.Radiobutton(mode_frame,text=label,variable=self.input_mode,
                            value=value,command=self.toggle_input_mode).pack(side="left",padx=(0,10))
        rows=(("recording","実プレイ動画",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),)),
              ("replay","リプレイ（任意）",(("ROFL","*.rofl"),)),
              ("music","楽曲",(("音声","*.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus *.mp4"),)),
              ("reference","参考動画 / URL",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),)),
              ("events_json","スキャンイベント",(("JSON","*.json"),)))
        self._file_widgets={}
        for i,(key,label,types) in enumerate(rows):
            r=i+1
            ttk.Label(files,text=label).grid(row=r,column=0,sticky="w",pady=2)
            entry=ttk.Entry(files,textvariable=self.fields[key])
            entry.grid(row=r,column=1,sticky="ew",padx=8,pady=2)
            button=ttk.Button(files,text="選択",command=lambda k=key,t=types:self.pick(k,t))
            button.grid(row=r,column=2)
            self._file_widgets[key]=(entry,button)
        files.columnconfigure(1,weight=1)
        sync=ttk.LabelFrame(p,text="02   試験版の同期情報（秒）",padding=8);sync.pack(fill="x",pady=(8,0))
        ttk.Label(sync,text="対象名（別名はカンマ区切り）").grid(row=0,column=0,columnspan=2,sticky="w")
        ttk.Entry(sync,textvariable=self.fields["aliases"]).grid(row=0,column=2,columnspan=2,sticky="ew",pady=2)
        for i,(k,label) in enumerate((("match0","試合時刻 A"),("video0","録画時刻 A"),("match1","試合時刻 B"),("video1","録画時刻 B"),("music_start","楽曲開始"),("music_duration","楽曲上限（任意）"))):
            r=1+i//2;c=(i%2)*2
            ttk.Label(sync,text=label).grid(row=r,column=c,sticky="w",padx=(0,5),pady=2)
            ttk.Entry(sync,textvariable=self.fields[k],width=14).grid(row=r,column=c+1,sticky="ew",pady=2,padx=(0,8))
        sync.columnconfigure(1,weight=1);sync.columnconfigure(3,weight=1)
        ttk.Checkbutton(sync,text="デスも採用する",variable=self.deaths).grid(row=4,column=0,columnspan=4,sticky="w",pady=(2,0))
        self._auto_clock_check=ttk.Checkbutton(sync,text="試合時計OCRで自動同期（Tesseractが必要）",variable=self.auto_clock,command=self._on_auto_clock)
        self._auto_clock_check.grid(row=5,column=0,columnspan=4,sticky="w")
        ttk.Label(sync,text="時計範囲 x,y,w,h (0〜1)").grid(row=6,column=0,columnspan=2,sticky="w")
        ttk.Entry(sync,textvariable=self.fields["clock_roi"]).grid(row=6,column=2,columnspan=2,sticky="ew")
        for c,k,label in ((0,"clock_start","OCR開始秒（任意）"),(2,"clock_end","OCR終了秒（任意）")):
            ttk.Label(sync,text=label).grid(row=7,column=c,sticky="w")
            ttk.Entry(sync,textvariable=self.fields[k],width=14).grid(row=7,column=c+1,sticky="ew")
        ttk.Checkbutton(sync,text="同じ試合の連続録画（途中カット・停止なし）",variable=self.same_match).grid(row=8,column=0,columnspan=4,sticky="w")
        self._auto_sync_check=ttk.Checkbutton(sync,text="自動同期（時計OCR・ROI自動検出）",variable=self.auto_sync,command=self._on_auto_sync)
        self._auto_sync_check.grid(row=9,column=0,columnspan=4,sticky="w")
        self.detect_btn=ttk.Button(sync,text="同期を自動検出",command=self.detect_sync)
        self.detect_btn.grid(row=10,column=0,sticky="w")
        ttk.Label(sync,textvariable=self.sync_status,wraplength=700).grid(row=10,column=1,columnspan=3,sticky="w")
        self.manual_anchor_widgets=[w for w in sync.grid_slaves() if int(w.grid_info()["row"]) in (1,2)]
        self.clock_widgets=[w for w in sync.grid_slaves() if int(w.grid_info()["row"]) in (6,7)]
        self.same_match_widgets=[w for w in sync.grid_slaves() if int(w.grid_info()["row"])==8]
        self.auto_sync_widgets=[w for w in sync.grid_slaves() if int(w.grid_info()["row"])==10]
        self._sync_mode_widgets=[self._auto_clock_check,self._auto_sync_check]
        self.toggle_sync_mode()
        out=ttk.LabelFrame(p,text="03   制作・出力",padding=8);out.pack(fill="x",pady=(8,0))
        ttk.Entry(out,textvariable=self.fields["output"]).pack(side="left",fill="x",expand=True)
        ttk.Button(out,text="新規MP4",command=self.pick_output).pack(side="right",padx=(8,0))
        kill=ttk.LabelFrame(p,text="04   キル時刻の手動追加・修正",padding=8);kill.pack(fill="x",pady=(8,0))
        self.kill_time_label=ttk.Label(kill,text="録画時刻（秒）")
        self.kill_time_label.grid(row=0,column=0,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_video_time,width=14).grid(row=0,column=1,sticky="ew",padx=(0,8),pady=2)
        ttk.Label(kill,text="キラー（空なら対象名）").grid(row=0,column=2,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_killer,width=18).grid(row=0,column=3,sticky="ew",pady=2)
        ttk.Label(kill,text="ビクティム（既定：敵）").grid(row=1,column=0,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_victim,width=18).grid(row=1,column=1,sticky="ew",padx=(0,8),pady=2)
        ttk.Button(kill,text="追加",command=self.add_manual_kill).grid(row=1,column=2,columnspan=2,sticky="ew",pady=2)
        ttk.Label(kill,textvariable=self.manual_status,wraplength=740).grid(row=2,column=0,columnspan=4,sticky="w")
        cols=("video_time","match_time","killer","victim","kind","note")
        self.manual_tree=ttk.Treeview(kill,columns=cols,show="headings",height=6,selectmode="browse")
        for key,label,width in (("video_time","録画時刻（秒）",110),("match_time","試合時刻（秒）",110),
                                ("killer","キラー",130),("victim","ビクティム",130),
                                ("kind","区分",110),("note","備考",200)):
            self.manual_tree.heading(key,text=label)
            self.manual_tree.column(key,width=width,stretch=True)
        self.manual_tree.grid(row=3,column=0,columnspan=4,sticky="ew",pady=(6,2))
        tree_scroll=ttk.Scrollbar(kill,orient="vertical",command=self.manual_tree.yview)
        tree_scroll.grid(row=3,column=4,sticky="ns",pady=(6,2))
        self.manual_tree.configure(yscrollcommand=tree_scroll.set)
        listbtns=ttk.Frame(kill);listbtns.grid(row=4,column=0,columnspan=5,sticky="ew",pady=(2,0))
        ttk.Button(listbtns,text="選択を修正",command=self.edit_manual_kill).pack(side="left",padx=(0,6))
        ttk.Button(listbtns,text="選択を削除",command=self.delete_manual_kill).pack(side="left",padx=(0,6))
        ttk.Button(listbtns,text="スキャナ時刻を修正",command=self.add_scanner_edit).pack(side="left",padx=(0,6))
        ttk.Button(listbtns,text="一覧を読み込み",command=self.load_manual_events).pack(side="left")
        kill.columnconfigure(1,weight=1);kill.columnconfigure(3,weight=1)
        preview=ttk.LabelFrame(p,text="05   下書きプレビュー",padding=8);preview.pack(fill="x",pady=(8,0))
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
        climax=ttk.LabelFrame(p,text="06   盛り上がり（クライマックス）",padding=8);climax.pack(fill="x",pady=(8,0))
        self.climax_detect_btn=ttk.Button(climax,text="盛り上がりを検出",command=self.detect_climax)
        self.climax_detect_btn.grid(row=0,column=0,sticky="w",padx=(0,6))
        ttk.Label(climax,textvariable=self.climax_status,wraplength=620).grid(row=0,column=1,columnspan=3,sticky="w")
        self.climax_canvas=tk.Canvas(climax,width=700,height=80,background="white",highlightthickness=1,highlightbackground="gray")
        self.climax_canvas.grid(row=1,column=0,columnspan=4,sticky="ew",pady=(6,2))
        ttk.Checkbutton(climax,text="最後のキルをドロップに合わせる",variable=self.climax_align).grid(row=2,column=0,columnspan=2,sticky="w")
        ttk.Label(climax,text="クライマックス時刻（秒、選択区間の先頭から、空欄＝自動）").grid(row=2,column=2,sticky="w")
        ttk.Entry(climax,textvariable=self.climax_override,width=10).grid(row=2,column=3,sticky="ew")
        ttk.Label(climax,text="検出は表示のみです。楽曲全体のエネルギー曲線から一番の盛り上がりと、その直前のドロップを探します。"
                  "ドロップがはっきりしない曲では、最後のキルは従来どおりビートに合わせます。",wraplength=740).grid(row=3,column=0,columnspan=4,sticky="w")
        ttk.Checkbutton(climax,text="楽曲の区間を自動選択する（盛り上がりを含む）",variable=self.music_section_auto).grid(row=4,column=0,columnspan=4,sticky="w")
        ttk.Label(climax,textvariable=self.music_section_status,wraplength=740).grid(row=5,column=0,columnspan=4,sticky="w")
        climax.columnconfigure(1,weight=1)
        # Section 07 "エフェクト" (design section 3.6): preset combo,
        # per-effect toggle + strength slider, kill-callout checkbox.
        # A preset fills the toggles/sliders; changing one by hand
        # switches the preset display to "カスタム" (EffectsState).
        effects=ttk.LabelFrame(p,text="07   エフェクト",padding=8);effects.pack(fill="x",pady=(8,0))
        ttk.Label(effects,text="プリセット").grid(row=0,column=0,sticky="w")
        self.effects_preset_combo=ttk.Combobox(effects,textvariable=self.effects_preset,
            values=list(EFFECT_PRESETS)+[EffectsState.CUSTOM],state="readonly",width=14)
        self.effects_preset_combo.grid(row=0,column=1,sticky="w",padx=(0,8))
        self.effects_preset_combo.bind("<<ComboboxSelected>>",self._on_effects_preset)
        ttk.Checkbutton(effects,text="キル表示（DOUBLE KILL など）を出す",variable=self.effects_callout,
                        command=self._on_effects_callout).grid(row=0,column=2,columnspan=2,sticky="w")
        self.effects_widgets={}
        for i,name in enumerate(ADOPTED_EFFECTS):
            r=1+i//2;c=(i%2)*2
            check=ttk.Checkbutton(effects,text=EFFECT_LABELS[name],variable=self.effects_on[name],
                                  command=lambda n=name:self._on_effect_toggled(n))
            check.grid(row=r,column=c,sticky="w")
            scale=ttk.Scale(effects,from_=0,to=1,length=130,orient="horizontal",
                            variable=self.effects_strength[name],
                            command=lambda _v,n=name:self._on_effect_strength(n))
            scale.grid(row=r,column=c+1,sticky="ew",padx=(0,8))
            self.effects_widgets[name]=(check,scale)
        ttk.Label(effects,text="05 プレビューで確認できます。キル瞬間の効果（フラッシュ・色収差・グリッチ・"
                  "ズームブラー・放射ブラー）はキルの前後だけにかかります。キル表示は日本語フォントが"
                  "見つからない環境では出ません（制作は止まりません）。",
                  wraplength=740).grid(row=1+len(ADOPTED_EFFECTS)//2+1,column=0,columnspan=4,sticky="w")
        effects.columnconfigure(1,weight=1);effects.columnconfigure(3,weight=1)
        # Section 08 "出力": encoder policy (NVENC) + output mode
        # (Shorts). The one-click controls are added by the one-click
        # feature; the section number is reserved by the bundle
        # design (07 = effects).
        output=ttk.LabelFrame(p,text="08   出力",padding=8);output.pack(fill="x",pady=(8,0))
        ttk.Label(output,text="エンコーダ").grid(row=0,column=0,sticky="w")
        enc_frame=ttk.Frame(output);enc_frame.grid(row=0,column=1,columnspan=3,sticky="w")
        for value,label in (("auto","自動（推奨）"),("nvenc","NVENC（NVIDIA GPU）"),("cpu","CPU（libx264）")):
            ttk.Radiobutton(enc_frame,text=label,variable=self.encoder_policy,
                            value=value).pack(side="left",padx=(0,10))
        ttk.Label(output,text="自動：NVIDIA GPU があれば NVENC、無ければ自動で libx264 になります。"
                  "NVENC を選ぶと、GPU が使えない場合は制作を開始しません。画質・ファイル形式は変わりません。",
                  wraplength=740).grid(row=1,column=0,columnspan=4,sticky="w")
        ttk.Label(output,textvariable=self.encoder_status,wraplength=740).grid(row=2,column=0,columnspan=4,sticky="w")
        # Shorts: output orientation. "横" is the existing 1920x1080
        # output; "縦" is 1080x1920 only (the chosen output path);
        # "両方" also writes <stem>_shorts.mp4. The vertical file is a
        # fixed centre crop (design section 4.3): framing cannot be
        # judged here, it needs the PC batch test with real eyes.
        ttk.Label(output,text="向き").grid(row=3,column=0,sticky="w")
        mode_frame=ttk.Frame(output);mode_frame.grid(row=3,column=1,columnspan=3,sticky="w")
        for value,label in (("horizontal","横（1920×1080）"),("vertical","縦（1080×1920・Shorts）"),("both","両方")):
            ttk.Radiobutton(mode_frame,text=label,variable=self.output_mode,
                            value=value).pack(side="left",padx=(0,10))
        ttk.Label(output,text="縦は中央を切り抜いた 1080×1920 です。60秒を超えると Shorts には分割が必要です。",
                  wraplength=740).grid(row=4,column=0,columnspan=4,sticky="w")
        # One-click production (design section 5.3): start with the
        # previous settings. Loads _last.json (or the selected preset),
        # refuses loudly on a missing asset, decides the output path
        # with create-only numbering, then runs the ordinary start()
        # flow -- including the 3D filming confirmation dialogs.
        # Disabled on first run (no _last.json yet).
        self.oneclick_btn=ttk.Button(output,text="ワンクリック制作（前回と同じ設定）",
                                     command=self.start_one_click)
        self.oneclick_btn.grid(row=5,column=0,columnspan=2,sticky="w",pady=(6,0))
        ttk.Label(output,textvariable=self.oneclick_status,wraplength=480).grid(row=5,column=2,columnspan=2,sticky="w",pady=(6,0))
        self._refresh_oneclick_button()
        settings=ttk.Frame(p);settings.pack(fill="x",pady=(8,0))
        ttk.Button(settings,text="演出・3D撮影設定",command=self.configure_production).pack(side="left")
        ttk.Label(settings,textvariable=self.settings_text,wraplength=610).pack(side="left",padx=8)
        actions=ttk.Frame(p);actions.pack(fill="x",pady=8)
        self.savebtn=ttk.Button(actions,text="計画・QA保存",command=self.save_result,state="disabled")
        self.savebtn.pack(side="right",padx=(8,0))
        self.revbtn=ttk.Button(actions,text="部分修正",command=self.start_revision)
        self.revbtn.pack(side="right",padx=(8,0))
        self.reveventsbtn=ttk.Button(actions,text="手動イベントで再計画",command=self.start_events_revision)
        self.reveventsbtn.pack(side="right",padx=(8,0))
        self.cancelbtn=ttk.Button(actions,text="停止予約",command=self.cancel,state="disabled")
        self.cancelbtn.pack(side="right",padx=(8,0))
        self.btn=ttk.Button(actions,text="Montage制作開始",command=self.start)
        self.btn.pack(side="left",fill="x",expand=True)
        ttk.Label(p,textvariable=self.status,wraplength=760).pack(anchor="w")
        self.log=tk.Text(p,height=7,wrap="word",state="disabled");self.log.pack(fill="both",expand=True,pady=(6,0))
        root.after(150,self.poll)

    def _on_auto_clock(self):
        if self.auto_clock.get():
            self.auto_sync.set(False)
        self.toggle_sync_mode()

    def _on_auto_sync(self):
        if self.auto_sync.get():
            self.auto_clock.set(False)
        self.toggle_sync_mode()

    def toggle_input_mode(self):
        """Show only the inputs the selected production mode needs.

        recording_only: events_json and replay are disabled (not
        required), and the sync-specific controls are hidden (the
        identity sync needs no anchors). replay_only: recording is
        disabled. both: everything enabled. Aliases / music start /
        duration / deaths stay visible in every mode -- they are still
        required (aliases and music) or still meaningful. The sync
        section itself is composed inside toggle_sync_mode().
        """
        mode=self.input_mode.get()
        rec_only=mode=="recording_only"
        rep_only=mode=="replay_only"
        for key,(entry,button) in self._file_widgets.items():
            if (rec_only and key in ("events_json","replay")) or \
                    (rep_only and key=="recording"):
                entry.configure(state="disabled")
                button.configure(state="disabled")
            else:
                entry.configure(state="normal")
                button.configure(state="normal")
        self.toggle_sync_mode()
        # The manual-kill input is a video time in both/recording-only
        # modes, but a match time in replay-only (there is no recording).
        # The label follows the mode so the user enters the right clock.
        self.kill_time_label.configure(
            text="試合時刻（秒）" if rep_only else "録画時刻（秒）")
        if rec_only:
            self.manual_status.set("録画のみモード：リプレイが無いため、キルは手動追加のみになります")
        elif rep_only:
            self.manual_status.set("リプレイモード：録画が無いため、映像は3D撮影で作ります。キルは試合時刻で入力します")
        else:
            self.manual_status.set(f"手動追加：{len(self.manual_events)}件")

    def toggle_sync_mode(self):
        """Show only the controls for the selected sync mode.

        The three modes are mutually exclusive: manual anchors,
        clock OCR (ROI entered by hand), auto sync (ROI auto-detected).
        Manual anchors show only when neither OCR mode is on; the ROI
        fields show only for clock OCR; the same-match confirmation
        shows for either OCR mode; the auto-detect button shows only
        for auto sync. Music start/duration (row 3) always show.

        In recording-only / replay-only mode there is no sync to enter
        (the identity sync is built by prepare()), so every
        sync-specific control is hidden -- including the two mode
        checkboxes themselves. Aliases / music / deaths (rows 0, 3, 4)
        are not part of this method and stay visible.
        """
        show_sync=self.input_mode.get()=="both"
        for widget in self._sync_mode_widgets:
            if show_sync: widget.grid()
            else: widget.grid_remove()
        show_manual = show_sync and not self.auto_clock.get() and not self.auto_sync.get()
        for widget in self.manual_anchor_widgets:
            if show_manual: widget.grid()
            else: widget.grid_remove()
        for widget in self.clock_widgets:
            if show_sync and self.auto_clock.get(): widget.grid()
            else: widget.grid_remove()
        for widget in self.same_match_widgets:
            if show_sync and (self.auto_clock.get() or self.auto_sync.get()): widget.grid()
            else: widget.grid_remove()
        for widget in self.auto_sync_widgets:
            if show_sync and self.auto_sync.get(): widget.grid()
            else: widget.grid_remove()

    def _detect_sync_sync(self, progress=lambda s: None):
        """Detect the sync by auto clock-OCR (synchronous core).

        Returns (sync, error): sync is a planner.Sync, or None when
        detection failed (error is the Japanese reason). Uses the
        cached derived_sync when it belongs to the current recording;
        otherwise runs read_clock_sync_auto() once and caches it.
        progress is a plain callback (no tkinter use here) so the
        caller can show progress on its own thread.
        """
        from . import media
        from .project import VIDEO
        from .sync_ocr import read_clock_sync_auto
        recording = self.fields["recording"].get().strip()
        if not recording:
            return None, "録画を登録してください"
        cached = self.derived_sync.get(recording)
        if cached is not None:
            return cached, None
        if not self.same_match.get():
            return None, "同じ試合の連続録画であることを確認してください"
        try:
            ffmpeg, _ffprobe = media.tools()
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
        self.sync_status.set("同期を自動検出中…（時計OCR、最大1〜2分かかります）")
        self.detect_btn.configure(state="disabled")

        def worker():
            try:
                sync, error = self._detect_sync_sync(
                    lambda s: self.messages.put(("progress", s)))
                if error is not None:
                    self.messages.put(("sync_failed", error))
                else:
                    self.messages.put(("sync_detected", sync))
            except Exception as e:
                self.messages.put(("sync_failed", str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def detect_climax(self):
        """Run climax/drop detection on the whole music file (display only).

        Decodes the file once (up to 900s) and runs detect_climax() on
        the energy curve. The result is shown in section 06 only; it
        does not change the plan until production runs, which detects
        on the selected section itself. Runs in a worker thread so the
        GUI stays responsive during the decode.
        """
        if self.running or self._climax_detecting:
            return
        music = self.fields["music"].get().strip()
        if not music:
            messagebox.showwarning("盛り上がり", "楽曲を登録してください")
            return
        self._climax_detecting = True
        self.climax_status.set("盛り上がりを検出中…（楽曲をデコードしています）")
        self.climax_detect_btn.configure(state="disabled")

        def worker():
            try:
                result, energy = self._detect_climax_sync(music)
                self.messages.put(("climax_detected", (result, energy)))
            except Exception as e:
                self.messages.put(("climax_failed", str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _detect_climax_sync(self, music):
        """Decode the whole music file and detect its climax/drop."""
        from . import media
        ffmpeg, ffprobe = media.tools()
        result, energy, _seconds, _total = detect_file(music, ffmpeg, ffprobe)
        return result, energy

    def _show_climax(self, result, energy):
        """Show a detection result in section 06 (main thread)."""
        try:
            start = float(self.fields["music_start"].get() or 0)
        except ValueError:
            start = 0.0
        try:
            duration = float(self.fields["music_duration"].get() or 0)
        except ValueError:
            duration = 0.0
        section = (start, duration) if duration > 0 else None
        self.climax_state.set_detected(result, energy, section)
        text = self.climax_state.summary_text()
        note = self.climax_state.section_text()
        self.climax_status.set(f"盛り上がり：{text}" + (f"（{note}）" if note else ""))
        self._draw_climax_curve()

    def _draw_climax_curve(self):
        """Draw the energy curve: climax section shaded, drop in red."""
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
        pts = []
        for i, v in enumerate(energy):
            pts.append(x(i * 0.5)); pts.append(y(v))
        if len(pts) >= 4:
            canvas.create_line(pts, fill="#2f6fb2", width=1)
        if result is not None and result.drop_time is not None:
            canvas.create_line(x(result.drop_time), 0, x(result.drop_time), h,
                               fill="red", width=2)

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
        self.effects_state.callout = self.effects_callout.get()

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
            ffmpeg, ffprobe = media.tools()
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
                return None, f"自動同期に失敗しました：{error}。手動アンカーを入力してください"
            return asdict(sync), None
        if self.auto_clock.get():
            return None, f"{action}は手動同期アンカーが必要です。試合時計OCRをオフにして、同期アンカー（試合時刻A/B・録画時刻A/B）を入力してください"
        anchors = self._anchors_dict()
        if anchors is None:
            return None, "同期アンカー（試合時刻A/B・録画時刻A/B）を数値で入力してください"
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
                # never apply a sync detected for another file.
                self.derived_sync.clear()
                self.sync_status.set("")
            self.fields[key].set(v)
            if key in ("events_json","recording"):
                # A previous session's manual-events file, if any, becomes
                # visible in the list as soon as the path is known.
                if self._ensure_manual_loaded():
                    self.refresh_manual_list()
    def pick_output(self):
        v=filedialog.asksaveasfilename(defaultextension=".mp4",filetypes=[("MP4","*.mp4")],confirmoverwrite=False)
        if v:self.fields["output"].set(v)
    def configure_production(self):
        if self.running:return
        dlg=tk.Toplevel(self.root);dlg.title("制作設定");dlg.transient(self.root)
        panel=ttk.Frame(dlg,padding=12);panel.pack(fill="both",expand=True)
        # Production mode (design section 5.4): おまかせ / 指示する /
        # 部分修正, shown explicitly. In おまかせ the instruction entry
        # is disabled, so an instruction is never silently ignored.
        # 部分修正 is a導線 to the revision buttons on the main window.
        ttk.Label(panel,text="制作モード").grid(row=0,column=0,sticky="w")
        mode_frame=ttk.Frame(panel);mode_frame.grid(row=0,column=1,sticky="w")
        for value,label in ((MODE_AUTO,"おまかせ"),(MODE_INSTRUCTED,"指示する"),(MODE_PARTIAL,"部分修正")):
            ttk.Radiobutton(mode_frame,text=label,variable=self.mode,
                            value=value,command=self._on_mode_changed).pack(side="left",padx=(0,10))
        ttk.Label(panel,text="演出プリセット").grid(row=1,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.preset,state="readonly",values=("auto","clean","cinematic","impact")).grid(row=1,column=1,sticky="ew")
        ttk.Label(panel,text="希望する演出（任意）").grid(row=2,column=0,sticky="w")
        self._instruction_entry=ttk.Entry(panel,textvariable=self.instruction,width=46)
        self._instruction_entry.grid(row=2,column=1,sticky="ew")
        ttk.Label(panel,text="任意の導入済みOllama").grid(row=3,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.model,state="readonly",values=("","qwen3:1.7b","qwen3:4b")).grid(row=3,column=1,sticky="ew")
        ttk.Label(panel,text="3D撮影（実機候補）").grid(row=4,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.capture_scope,state="readonly",values=("off","scan","first","all")).grid(row=4,column=1,sticky="ew")
        ttk.Checkbutton(panel,text="BLUE側 thirdを実機目視で承認済み",variable=self.approved_blue).grid(row=5,column=0,columnspan=2,sticky="w")
        ttk.Checkbutton(panel,text="RED側 thirdを実機目視で承認済み",variable=self.approved_red).grid(row=6,column=0,columnspan=2,sticky="w")
        ttk.Label(panel,text="off=録画のみ、scan=イベント取得のみ（JSON欄を空に）、first=1カット、all=全撮影候補。事前に対応リプレイを1xで一時停止・俯瞰対象固定し、他のカメラアプリを閉じてください。LoL撮影とOllamaの併用はこの版では停止します。モデル導入・起動は自動では行いません。",
                  wraplength=530).grid(row=7,column=0,columnspan=2,sticky="w",pady=8)
        # Partial-mode guidance: shown only when 部分修正 is selected.
        self._mode_note=ttk.Label(panel,text="",wraplength=530)
        self._mode_note.grid(row=8,column=0,columnspan=2,sticky="w")
        # Project presets (design section 5.2): save the current
        # settings under a name, or load a saved one. Approvals are
        # never saved (they are re-taken every production).
        ttk.Label(panel,text="プリセット名").grid(row=9,column=0,sticky="w")
        preset_row=ttk.Frame(panel);preset_row.grid(row=9,column=1,sticky="ew")
        ttk.Entry(preset_row,textvariable=self.preset_name,width=20).pack(side="left")
        ttk.Button(preset_row,text="保存",command=self._save_preset_from_dialog).pack(side="left",padx=(6,0))
        ttk.Label(panel,text="プリセット読込").grid(row=10,column=0,sticky="w")
        load_row=ttk.Frame(panel);load_row.grid(row=10,column=1,sticky="ew")
        self._preset_combo=ttk.Combobox(load_row,textvariable=self.selected_preset,
                                        state="readonly",width=20)
        self._preset_combo.pack(side="left")
        ttk.Button(load_row,text="読込",command=lambda:self._load_preset_from_dialog(dlg)).pack(side="left",padx=(6,0))
        self._refresh_preset_list()
        self._preset_status=tk.StringVar(value="")
        ttk.Label(panel,textvariable=self._preset_status,wraplength=530).grid(row=11,column=0,columnspan=2,sticky="w")
        self._on_mode_changed()
        def close_settings():
            self.settings_text.set(f"{self.preset.get()} / 撮影 {self.capture_scope.get()} / AI {self.model.get() or 'なし'} / モード {MODE_LABELS.get(self.mode.get(),self.mode.get())}")
            dlg.destroy()
        ttk.Button(panel,text="確定",command=close_settings).grid(row=12,column=1,sticky="e")
        dlg.protocol("WM_DELETE_WINDOW",close_settings)
        panel.columnconfigure(1,weight=1)
        dlg.grab_set()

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

    def settings(self,revision=False):
        # Production mode (design section 5.4): おまかせ ignores the
        # instruction field; 指示する / 部分修正 use it as-is.
        opts={"instruction":instruction_for_mode(self.mode.get(),self.instruction.get()),"preset":self.preset.get()}
        if self.model.get():
            if revision:raise ValueError("部分修正ではルール演出を使用します。AIをなしにしてください")
            if self.capture_scope.get()!="off":raise ValueError("LoL撮影とOllamaは同一ジョブで併用しません")
            if not messagebox.askyesno("ローカルAI使用確認","導入済み・起動済みのローカルOllama 1回のみの利用を許可しますか？"):
                return None
            opts["model"]=self.model.get()
        if self.capture_scope.get()!="off":
            ledger={}
            if self.approved_blue.get():ledger["BLUE"]=["third"]
            if self.approved_red.get():ledger["RED"]=["third"]
            if revision and self.capture_scope.get()=="scan":raise ValueError("部分修正で新規イベント取得はできません")
            if self.capture_scope.get()!="scan" and not ledger:raise ValueError("実機目視で承認済みのサイドが必要です")
            if not messagebox.askyesno("実機撮影の個別確認",
                "今回登録したROFLと録画・スキャンが同じ試合ですか？ 対応リプレイを開いて1x一時停止・俯瞰対象固定にし、他のカメラアプリを閉じましたか？ この1回の撮影を許可しますか？"):
                return None
            opts["capture"]={"scope":"changed" if revision else self.capture_scope.get(),
                             "confirmed_same_replay":True,"confirmed_exclusive":True,"approved":ledger}
        return opts

    def _launch(self,job):
        self.running=True;self.stop.clear();self.btn.configure(state="disabled");self.revbtn.configure(state="disabled");self.reveventsbtn.configure(state="disabled")
        self.cancelbtn.configure(state="normal");self.savebtn.configure(state="disabled")
        self.preview_build_btn.configure(state="disabled");self.oneclick_btn.configure(state="disabled")
        self.result=None;self.status.set("素材を確認しています")
        def worker():
            try:self.messages.put(("result",job(self.stop,lambda s:self.messages.put(("progress",s)))))
            except Exception as e:self.messages.put(("error",str(e)))
        threading.Thread(target=worker,daemon=False).start()

    def cancel(self):
        if self.running:
            self.stop.set();self.cancelbtn.configure(state="disabled")
            self.append("停止予約: 実行中のFFmpeg処理が終了した安全境界、または撮影停止時に止めます。")

    def start(self):
        if self.running:return
        if self._preview_building:
            messagebox.showwarning("下書きプレビュー","下書きプレビューの作成中です。終わってから制作を開始してください");return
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
        values={k:v.get() for k,v in self.fields.items()}
        values["include_deaths"]=self.deaths.get()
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
        values["project_preset"]=self.selected_preset.get()
        try:
            project=project_from_fields(values)
            if project.get("input_mode")=="recording_only":
                # Manual kills are the only event source: refuse to
                # start with none (same fail-loud rule as a failed
                # manual save -- never produce a plan that silently
                # drops what the user entered, or in this case an
                # empty plan). 3D capture is not available without a
                # replay, so a capture scope other than "off" is
                # refused instead of silently ignored.
                if not self.manual_events:
                    raise ValueError("録画のみモードでは手動キルが少なくとも1件必要です。先にキル時刻を追加してください")
                if self.capture_scope.get()!="off":
                    raise ValueError("録画のみモードでは3D撮影はできません。撮影を「off」にしてください")
            if project.get("input_mode")=="replay_only":
                # Replay-only has no recording: the filmed take IS the
                # footage, so filming is required. Scope "scan" only
                # acquires events (no footage) and is refused here with
                # a clear message instead of failing later in rendering.
                if self.capture_scope.get()=="off":
                    raise ValueError("リプレイモードでは3D撮影が必要です。撮影を first / all にしてください")
                if self.capture_scope.get()=="scan":
                    raise ValueError("リプレイモードでは撮影 scope は first / all にしてください（scan だけでは映像ができません）")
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
            if not values["output"]:raise ValueError("新規出力先を選択してください")
            opts=self.settings()
            if opts is None:return
            # One-click: auto-save the started settings as _last.json
            # (design section 5.2). A save failure is logged, never
            # blocks the production itself.
            self._save_last_preset(values["output"])
        except (ValueError,TypeError) as e:
            messagebox.showwarning("入力不足",str(e));return
        self._launch(lambda stop,progress:produce(project,values["output"],stop=stop,progress=progress,
                                                  effects=self.effects_state.effects_dict(),
                                                  callout=self.effects_state.callout,**opts))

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
        self._launch(lambda stop,progress:revise_events(
            manifest,output,manual_events_json=mpath,
            instruction=self.instruction.get(),preset=self.preset.get(),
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
        values["output_dir"]=str(Path(out).parent) if out else ""
        values.update({
            "include_deaths":self.deaths.get(),"auto_clock":self.auto_clock.get(),
            "auto_sync":self.auto_sync.get(),"same_match":self.same_match.get(),
            "input_mode":self.input_mode.get(),
            "climax_align":self.climax_align.get(),"climax_override":self.climax_override.get(),
            "music_section_auto":self.music_section_auto.get(),
            "encoder_policy":self.encoder_policy.get(),"output_mode":self.output_mode.get(),
            "preset":self.preset.get(),"instruction":self.instruction.get(),
            "model":self.model.get(),"capture_scope":self.capture_scope.get(),
            "mode":self.mode.get(),"project_preset":self.selected_preset.get(),
            "effects_preset":self.effects_state.preset_name,
            "effects":self.effects_state.effects_dict(),
            "callout":self.effects_state.callout})
        return values

    def _apply_preset_values(self,values):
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
        self.same_match.set(values["same_match"])
        self.input_mode.set(values["input_mode"])
        self.climax_align.set(values["climax_align"])
        self.climax_override.set(values["climax_override"])
        self.music_section_auto.set(values["music_section_auto"])
        self.music_section_status.set(self.music_section_state.MANUAL_STATUS
            if not values["music_section_auto"] else "楽曲の区間を自動選択します")
        self.encoder_policy.set(values["encoder_policy"])
        self.output_mode.set(values["output_mode"])
        self.preset.set(values["preset"])
        self.instruction.set(values["instruction"])
        self.model.set(values["model"])
        self.capture_scope.set(values["capture_scope"])
        self.mode.set(values["mode"])
        self.selected_preset.set(values["project_preset"])
        # Effects: apply per-effect so the preset display is derived
        # (it becomes "カスタム" unless the result matches a preset
        # exactly). The callout flag is restored, the approvals are not.
        for name in ADOPTED_EFFECTS:
            self.effects_state.set_effect(name,name in values["effects"],
                                          values["effects"].get(name,0))
        self.effects_state.callout=bool(values["callout"])
        self._refresh_effect_widgets()
        self.approved_blue.set(False)
        self.approved_red.set(False)
        self.toggle_input_mode()
        self.toggle_sync_mode()
        self._on_mode_changed()
        self.settings_text.set(f"{self.preset.get()} / 撮影 {self.capture_scope.get()} / AI {self.model.get() or 'なし'} / モード {MODE_LABELS.get(self.mode.get(),self.mode.get())}")

    def _save_last_preset(self,output):
        """Auto-save the settings of a started production as
        _last.json, so one-click production can reuse them. A save
        failure is logged, never blocks the production itself."""
        try:
            save_preset(self.projects_dir/(LAST_PRESET_NAME+".json"),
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
        if btn is None:
            return
        source=resolve_one_click_source(self.projects_dir,self.selected_preset.get())
        btn.configure(state="normal" if source is not None else "disabled")
        self.oneclick_status.set("前回の設定で制作できます" if source is not None
                                 else "前回の設定がありません（初回は通常の制作を行ってください）")

    def _save_preset_from_dialog(self):
        """Save the current settings under the typed preset name."""
        name=self.preset_name.get()
        try:
            path=preset_path(self.projects_dir,name)
            save_preset(path,self._collect_preset_values())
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
            values=load_preset(preset_path(self.projects_dir,name))
        except FileNotFoundError:
            messagebox.showwarning("プリセット読込",f"プリセット「{name}」が見つかりません");return
        except (ValueError,OSError) as e:
            messagebox.showwarning("プリセット読込",str(e));return
        values,missing=restore_values(values)
        self._apply_preset_values(values)
        if missing:
            labels={"recording":"実プレイ動画","replay":"リプレイ","music":"楽曲",
                    "reference":"参考動画 / URL","events_json":"スキャンイベント"}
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
            values=load_preset(source)
        except (ValueError,OSError) as e:
            messagebox.showwarning("ワンクリック制作",str(e));return
        values,missing=restore_values(values)
        if missing:
            labels={"recording":"実プレイ動画","replay":"リプレイ","music":"楽曲",
                    "reference":"参考動画 / URL","events_json":"スキャンイベント"}
            messagebox.showwarning("ワンクリック制作",
                "次の素材が見つからないため開始できません："+", ".join(labels.get(k,k) for k in missing));return
        ok,msg=mode_allows_production(values["mode"])
        if not ok:
            messagebox.showwarning("制作モード",msg);return
        self._apply_preset_values(values)
        try:
            output=one_click_output_path(values["output_dir"],values["recording"],
                                         values["output_mode"])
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
        try:
            project = project_from_fields(values)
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

    def build_preview(self):
        """Build the draft preview in a worker thread (section 05).

        The worker prepares the plan, shows the timeline + thumbnails
        immediately, then renders the draft video. Results arrive
        through poll() so the GUI stays responsive. While a draft is
        building, production start is disabled (CPU contention); while
        a production runs, this button is disabled."""
        if self.running or self._preview_building:
            return
        project = self._preview_project()
        if project is None:
            return
        # A rebuild discards the previous draft: its plan is stale now.
        self._cleanup_preview_draft()
        self.stop_preview(silent=True)
        self._preview_building = True
        self.preview_build_btn.configure(state="disabled")
        self.oneclick_btn.configure(state="disabled")
        self.btn.configure(state="disabled")
        self.revbtn.configure(state="disabled")
        self.reveventsbtn.configure(state="disabled")
        self.preview_play_btn.configure(state="disabled")
        self.preview_status.set("下書きプレビュー：計画を作成中…")

        def worker():
            try:
                self._preview_worker(project)
            except Exception as e:
                self.messages.put(("preview_failed", str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _preview_worker(self, project):
        """Draft-preview worker (no tkinter use here)."""
        from . import media
        from .direction import choose_direction, shot_style
        from .project import prepare
        root = None
        try:
            _video, _music, plan, _ffmpeg, _ffprobe, _start = prepare(
                project, progress=lambda s: self.messages.put(("progress", s)))
            model = timeline_model(plan)
            # Rule-based direction only: the preview must never wait
            # on an Ollama call.
            style, _info = choose_direction(self.instruction.get(),
                                            self.preset.get(), model=None)
            # Section 07 effects apply to the draft too (the same
            # effect_filter renders it), so the preview shows what the
            # final export will look like.
            style = with_effects(style, self.effects_state.effects_dict(),
                                 self.effects_state.callout)
            styles = {s["shot_id"]: shot_style(style, s)
                      for s in plan["shots"]}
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
            ffmpeg, _ffprobe = media.tools()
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
        ttk.Label(frame, text="タイムライン（横軸：出力動画の時間）").pack(anchor="w", pady=(6, 0))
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
            "960×540・60fps・音声付き（ルール演出で表示）")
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
                self._preview_shot_label.configure(
                    text=f"{band['shot_id']}：{band['start_seconds']:.2f}〜{band['end_seconds']:.2f}秒・"
                         f"長さ{band['length_seconds']:.2f}秒・キル{band['kill_count']}件・"
                         f"イベント{band['event_count']}件")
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
    def poll(self):
        try:
            while True:
                tag,data=self.messages.get_nowait()
                if tag=="progress":
                    self.status.set(data);self.append(data)
                elif tag=="sync_detected":
                    self._detecting=False
                    self.detect_btn.configure(state="normal")
                    self._show_derived_sync(data)
                    # A new sync changes the plan: the draft is stale.
                    self._mark_preview_stale()
                elif tag=="sync_failed":
                    self._detecting=False
                    self.detect_btn.configure(state="normal")
                    msg=f"自動同期に失敗しました：{data}。手動アンカーを入力してください"
                    self.sync_status.set(msg);self.append(msg)
                    messagebox.showwarning("自動同期",msg)
                elif tag=="climax_detected":
                    self._climax_detecting=False
                    self.climax_detect_btn.configure(state="normal")
                    self._show_climax(*data)
                    # A climax result is display-only here; the plan
                    # detects on its own selected section, so the draft
                    # is not marked stale.
                elif tag=="climax_failed":
                    self._climax_detecting=False
                    self.climax_detect_btn.configure(state="normal")
                    msg=f"盛り上がりの検出に失敗しました：{data}"
                    self.climax_status.set(msg);self.append(msg)
                    messagebox.showwarning("盛り上がり",msg)
                elif tag=="preview_plan":
                    plan, model, key = data
                    self._apply_music_section(plan)
                    self.preview_state.set_building(plan, key)
                    self.preview_timeline = model
                    self._preview_selected = model["shots"][0]["shot_id"] if model["shots"] else None
                    self.preview_status.set("下書きプレビュー：タイムラインを表示中（下書き描画中）")
                    self._refresh_preview_window()
                elif tag=="preview_thumbnails":
                    self.preview_thumbs = data
                    self._refresh_preview_window()
                elif tag=="preview_progress":
                    self.preview_status.set(data)
                elif tag=="preview_ready":
                    self._preview_building=False
                    self.btn.configure(state="normal");self.revbtn.configure(state="normal");self.reveventsbtn.configure(state="normal")
                    self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
                    if self.preview_state.state == "building":
                        self._preview_root = data["root"]
                        self.preview_state.set_ready(data["draft_path"])
                        qa = data["qa"]
                        self.preview_status.set(f"下書きプレビュー：再生できます（{qa.get('width', 960)}×{qa.get('height', 540)}・60fps・{qa.get('video_seconds', 0):.1f}秒）")
                        self.preview_play_btn.configure(state="normal")
                    else:
                        # Became stale while building: discard the fresh draft.
                        discard_draft(data["root"])
                        self.preview_status.set("下書きプレビュー：古いプレビューです — 作り直してください")
                    self._refresh_preview_window()
                elif tag=="preview_failed":
                    self._preview_building=False
                    self.btn.configure(state="normal");self.revbtn.configure(state="normal");self.reveventsbtn.configure(state="normal")
                    self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
                    self.preview_state.clear()
                    self.preview_status.set(f"下書きプレビューの作成に失敗しました：{data}")
                    self.append(f"下書きプレビューの作成に失敗しました：{data}")
                    self._refresh_preview_window()
                elif tag=="preview_no_draft":
                    self._preview_building=False
                    self.btn.configure(state="normal");self.revbtn.configure(state="normal");self.reveventsbtn.configure(state="normal")
                    self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
                    self.preview_status.set(data + "（タイムラインで確認してください）")
                    self._refresh_preview_window()
                else:
                    self.running=False;self.btn.configure(state="normal");self.revbtn.configure(state="normal");self.reveventsbtn.configure(state="normal");self.cancelbtn.configure(state="disabled")
                    self.preview_build_btn.configure(state="normal");self._refresh_oneclick_button()
                    if tag=="result":
                        self.result=data;self.savebtn.configure(state="normal")
                        self._apply_music_section(data.get("plan"))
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
                        if data["qa"].get("freeze_candidate_shots"):
                            self.append("停止画候補の目視確認が必要です。")
                        self.append("実際のLoL映像の芸術品質・対象追従の正式受入は別工程です。")
                        # A production changed the plan: the draft is stale.
                        self._mark_preview_stale()
                    else:self.status.set("HOLD: 出力未確定");self.append(data)
        except queue.Empty:pass
        # Notice when the user closes the ffplay window.
        if self._ffplay_proc is not None and self._ffplay_proc.poll() is not None:
            self._ffplay_proc = None
            self.preview_stop_btn.configure(state="disabled")
            if self.preview_state.is_ready():
                self.preview_status.set("再生が終了しました")
        self.root.after(150,self.poll)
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
        self.stop_preview(silent=True)
        self._cleanup_preview_draft()
        self.root.destroy()


def main():
    root=tk.Tk();Studio(root);root.mainloop()
