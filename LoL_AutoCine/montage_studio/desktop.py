"""Independent Japanese preview UI; no legacy UI, Task or replay API changes."""
from __future__ import annotations

import json
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk, messagebox, simpledialog

from .manual_add import build_manual_add, manual_events_path_for
from .manual_events import SCHEMA
from .production import produce, revise
from .direction import revision_range


def project_from_fields(values):
    """Pure UI boundary; snapshot only on the Tk main thread."""
    required=("recording","music","aliases") if values.get("allow_event_scan") else ("recording","music","events_json","aliases")
    if any(not values.get(k,"").strip() for k in required):
        raise ValueError("録画・楽曲・イベントJSON・対象名が必要です")
    project={"schema":"AC_MONTAGE_PROJECT_V1",
        **{k:values.get(k,"").strip() for k in ("recording","music","events_json")},
        "player_aliases":[x.strip() for x in values["aliases"].split(",") if x.strip()],
        "music_start":float(values.get("music_start") or 0),
        "preferences":{"include_deaths":bool(values.get("include_deaths",False))}}
    if values.get("auto_clock"):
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
    return project


class Studio:
    def __init__(self,root):
        self.root=root
        root.title("AutoCine | Montage Studio（制作候補版）")
        root.geometry("960x820");root.minsize(780,680);root.protocol("WM_DELETE_WINDOW",self.close)
        self.messages=queue.Queue();self.running=False;self.result=None
        self.stop=threading.Event()
        self.preset=tk.StringVar(value="auto")
        self.instruction=tk.StringVar(value="")
        self.model=tk.StringVar(value="")
        self.capture_scope=tk.StringVar(value="off")
        self.approved_blue=tk.BooleanVar(value=False);self.approved_red=tk.BooleanVar(value=False)
        self.settings_text=tk.StringVar(value="自動演出 / 録画のみ / AIなし")
        self.fields={k:tk.StringVar(value="0" if k=="music_start" else "") for k in (
            "recording","replay","music","reference","events_json","aliases","match0","video0","match1","video1","music_start","music_duration","output","clock_roi","clock_start","clock_end")}
        self.deaths=tk.BooleanVar(value=False)
        self.auto_clock=tk.BooleanVar(value=False)
        self.same_match=tk.BooleanVar(value=False)
        self.manual_events=[]
        self.kill_video_time=tk.StringVar(value="")
        self.kill_killer=tk.StringVar(value="")
        self.kill_victim=tk.StringVar(value="敵")
        self.manual_status=tk.StringVar(value="手動追加：0件")
        self.status=tk.StringVar(value="素材を登録してください")
        p=ttk.Frame(root,padding=(18,12));p.pack(fill="both",expand=True)
        ttk.Label(p,text="Montage Studio",font=("Segoe UI",22,"bold")).pack(anchor="w")
        ttk.Label(p,text="Montage制作 · 1080p / 60FPS · ローカル処理").pack(anchor="w",pady=(0,8))
        ttk.Label(p,text="制作候補版：録画編集・任意の3D撮影・区間修正。実機未検証の撮影は本人の事前確認が必要です。",
                  wraplength=740).pack(anchor="w",pady=(0,8))
        files=ttk.LabelFrame(p,text="01   素材登録",padding=8);files.pack(fill="x")
        rows=(("recording","実プレイ動画",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),)),
              ("replay","リプレイ（任意）",(("ROFL","*.rofl"),)),
              ("music","楽曲",(("音声","*.wav *.mp3 *.flac *.m4a *.aac *.ogg *.opus *.mp4"),)),
              ("reference","参考動画 / URL",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),)),
              ("events_json","スキャンイベント",(("JSON","*.json"),)))
        for i,(key,label,types) in enumerate(rows):
            ttk.Label(files,text=label).grid(row=i,column=0,sticky="w",pady=2)
            ttk.Entry(files,textvariable=self.fields[key]).grid(row=i,column=1,sticky="ew",padx=8,pady=2)
            ttk.Button(files,text="選択",command=lambda k=key,t=types:self.pick(k,t)).grid(row=i,column=2)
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
        ttk.Checkbutton(sync,text="試合時計OCRで自動同期（Tesseractが必要）",variable=self.auto_clock,command=self.toggle_clock).grid(row=5,column=0,columnspan=4,sticky="w")
        ttk.Label(sync,text="時計範囲 x,y,w,h (0〜1)").grid(row=6,column=0,columnspan=2,sticky="w")
        ttk.Entry(sync,textvariable=self.fields["clock_roi"]).grid(row=6,column=2,columnspan=2,sticky="ew")
        for c,k,label in ((0,"clock_start","OCR開始秒（任意）"),(2,"clock_end","OCR終了秒（任意）")):
            ttk.Label(sync,text=label).grid(row=7,column=c,sticky="w")
            ttk.Entry(sync,textvariable=self.fields[k],width=14).grid(row=7,column=c+1,sticky="ew")
        ttk.Checkbutton(sync,text="同じ試合の連続録画（途中カット・停止なし）",variable=self.same_match).grid(row=8,column=0,columnspan=4,sticky="w")
        self.clock_widgets=[w for w in sync.grid_slaves() if int(w.grid_info()["row"])>=6]
        self.toggle_clock()
        out=ttk.LabelFrame(p,text="03   制作・出力",padding=8);out.pack(fill="x",pady=(8,0))
        ttk.Entry(out,textvariable=self.fields["output"]).pack(side="left",fill="x",expand=True)
        ttk.Button(out,text="新規MP4",command=self.pick_output).pack(side="right",padx=(8,0))
        kill=ttk.LabelFrame(p,text="04   キル時刻の手動追加（追加のみ）",padding=8);kill.pack(fill="x",pady=(8,0))
        ttk.Label(kill,text="録画時刻（秒）").grid(row=0,column=0,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_video_time,width=14).grid(row=0,column=1,sticky="ew",padx=(0,8),pady=2)
        ttk.Label(kill,text="キラー（空なら対象名）").grid(row=0,column=2,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_killer,width=18).grid(row=0,column=3,sticky="ew",pady=2)
        ttk.Label(kill,text="ビクティム（既定：敵）").grid(row=1,column=0,sticky="w")
        ttk.Entry(kill,textvariable=self.kill_victim,width=18).grid(row=1,column=1,sticky="ew",padx=(0,8),pady=2)
        ttk.Button(kill,text="追加",command=self.add_manual_kill).grid(row=1,column=2,columnspan=2,sticky="ew",pady=2)
        ttk.Label(kill,textvariable=self.manual_status,wraplength=740).grid(row=2,column=0,columnspan=4,sticky="w")
        kill.columnconfigure(1,weight=1);kill.columnconfigure(3,weight=1)
        settings=ttk.Frame(p);settings.pack(fill="x",pady=(8,0))
        ttk.Button(settings,text="演出・3D撮影設定",command=self.configure_production).pack(side="left")
        ttk.Label(settings,textvariable=self.settings_text,wraplength=610).pack(side="left",padx=8)
        actions=ttk.Frame(p);actions.pack(fill="x",pady=8)
        self.savebtn=ttk.Button(actions,text="計画・QA保存",command=self.save_result,state="disabled")
        self.savebtn.pack(side="right",padx=(8,0))
        self.revbtn=ttk.Button(actions,text="部分修正",command=self.start_revision)
        self.revbtn.pack(side="right",padx=(8,0))
        self.cancelbtn=ttk.Button(actions,text="停止予約",command=self.cancel,state="disabled")
        self.cancelbtn.pack(side="right",padx=(8,0))
        self.btn=ttk.Button(actions,text="Montage制作開始",command=self.start)
        self.btn.pack(side="left",fill="x",expand=True)
        ttk.Label(p,textvariable=self.status,wraplength=760).pack(anchor="w")
        self.log=tk.Text(p,height=7,wrap="word",state="disabled");self.log.pack(fill="both",expand=True,pady=(6,0))
        root.after(150,self.poll)

    def toggle_clock(self):
        for widget in self.clock_widgets:
            if self.auto_clock.get():widget.grid()
            else:widget.grid_remove()

    def _manual_fail(self,msg):
        self.manual_status.set(msg);self.append(msg)
        messagebox.showwarning("手動追加",msg)

    def save_manual_events(self):
        """Write the in-memory manual-events list to its JSON file. Returns the path, or None."""
        path=manual_events_path_for(self.fields["events_json"].get(),self.fields["recording"].get())
        if path is None:return None
        try:
            with open(path,"w",encoding="utf-8") as f:
                json.dump({"schema":SCHEMA,"events":self.manual_events},f,ensure_ascii=False,indent=2)
        except OSError as e:
            msg=f"手動イベントの保存に失敗しました：{e}"
            self.manual_status.set(msg);self.append(msg)
            return None
        return path

    def add_manual_kill(self):
        """Step 3 add-only: video time -> match time -> validate -> save. No edit/delete yet."""
        if self.running:return
        raw=self.kill_video_time.get().strip()
        try:video_time=float(raw)
        except (TypeError,ValueError):
            self._manual_fail(f"録画時刻は数値で入力してください（入力：{raw!r}）");return
        if self.auto_clock.get():
            self._manual_fail("手動追加は手動同期アンカーが必要です。試合時計OCRをオフにして、同期アンカー（試合時刻A/B・録画時刻A/B）を入力してください");return
        try:anchors={k:float(self.fields[k].get()) for k in ("match0","video0","match1","video1")}
        except (TypeError,ValueError):
            self._manual_fail("同期アンカー（試合時刻A/B・録画時刻A/B）を数値で入力してください");return
        aliases=[a.strip() for a in self.fields["aliases"].get().split(",") if a.strip()]
        killer=self.kill_killer.get().strip() or (aliases[0] if aliases else "")
        victim=self.kill_victim.get().strip()
        try:
            entries,match_time,warnings=build_manual_add(self.manual_events,video_time,anchors,killer,victim)
        except ValueError as e:
            self._manual_fail(str(e));return
        self.manual_events=entries
        path=self.save_manual_events()
        msg=(f"手動キルを追加しました：録画 {video_time}秒 → 試合 {match_time:.3f}秒（{killer} → {victim}）／計 {len(self.manual_events)}件")
        if warnings:msg+="／注意："+"；".join(warnings)
        if path:msg+=f"／保存：{path}"
        else:msg+="／保存先が決まらずメモリのみに保持しています（録画またはスキャンイベントを登録してください）"
        self.manual_status.set(msg);self.append(msg)
        self.kill_video_time.set("")

    def pick(self,key,types):
        v=filedialog.askopenfilename(filetypes=[*types,("すべて","*.*")])
        if v:self.fields[key].set(v)
    def pick_output(self):
        v=filedialog.asksaveasfilename(defaultextension=".mp4",filetypes=[("MP4","*.mp4")],confirmoverwrite=False)
        if v:self.fields["output"].set(v)
    def configure_production(self):
        if self.running:return
        dlg=tk.Toplevel(self.root);dlg.title("制作設定");dlg.transient(self.root)
        panel=ttk.Frame(dlg,padding=12);panel.pack(fill="both",expand=True)
        ttk.Label(panel,text="演出プリセット").grid(row=0,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.preset,state="readonly",values=("auto","clean","cinematic","impact")).grid(row=0,column=1,sticky="ew")
        ttk.Label(panel,text="希望する演出（任意）").grid(row=1,column=0,sticky="w")
        ttk.Entry(panel,textvariable=self.instruction,width=46).grid(row=1,column=1,sticky="ew")
        ttk.Label(panel,text="任意の導入済みOllama").grid(row=2,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.model,state="readonly",values=("","qwen3:1.7b","qwen3:4b")).grid(row=2,column=1,sticky="ew")
        ttk.Label(panel,text="3D撮影（実機候補）").grid(row=3,column=0,sticky="w")
        ttk.Combobox(panel,textvariable=self.capture_scope,state="readonly",values=("off","scan","first","all")).grid(row=3,column=1,sticky="ew")
        ttk.Checkbutton(panel,text="BLUE側 thirdを実機目視で承認済み",variable=self.approved_blue).grid(row=4,column=0,columnspan=2,sticky="w")
        ttk.Checkbutton(panel,text="RED側 thirdを実機目視で承認済み",variable=self.approved_red).grid(row=5,column=0,columnspan=2,sticky="w")
        ttk.Label(panel,text="off=録画のみ、scan=イベント取得のみ（JSON欄を空に）、first=1カット、all=全撮影候補。事前に対応リプレイを1xで一時停止・俯瞰対象固定し、他のカメラアプリを閉じてください。LoL撮影とOllamaの併用はこの版では停止します。モデル導入・起動は自動では行いません。",
                  wraplength=530).grid(row=6,column=0,columnspan=2,sticky="w",pady=8)
        def close_settings():
            self.settings_text.set(f"{self.preset.get()} / 撮影 {self.capture_scope.get()} / AI {self.model.get() or 'なし'}")
            dlg.destroy()
        ttk.Button(panel,text="確定",command=close_settings).grid(row=7,column=1,sticky="e")
        dlg.protocol("WM_DELETE_WINDOW",close_settings)
        panel.columnconfigure(1,weight=1)
        dlg.grab_set()

    def settings(self,revision=False):
        opts={"instruction":self.instruction.get(),"preset":self.preset.get()}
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
        self.running=True;self.stop.clear();self.btn.configure(state="disabled");self.revbtn.configure(state="disabled")
        self.cancelbtn.configure(state="normal");self.savebtn.configure(state="disabled")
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
        values={k:v.get() for k,v in self.fields.items()}
        values["include_deaths"]=self.deaths.get()
        values["auto_clock"]=self.auto_clock.get()
        values["same_match"]=self.same_match.get()
        values["allow_event_scan"]=self.capture_scope.get()!="off"
        try:
            project=project_from_fields(values)
            if self.manual_events:
                mpath=self.save_manual_events()
                if mpath is None:raise ValueError("手動イベントの保存に失敗したため、制作を開始しません")
                project["manual_events_json"]=mpath
            if not values["output"]:raise ValueError("新規出力先を選択してください")
            opts=self.settings()
            if opts is None:return
        except (ValueError,TypeError) as e:
            messagebox.showwarning("入力不足",str(e));return
        self._launch(lambda stop,progress:produce(project,values["output"],stop=stop,progress=progress,**opts))

    def start_revision(self):
        if self.running:return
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

    def append(self,msg):
        self.log.configure(state="normal");self.log.insert("end",msg+"\n");self.log.see("end");self.log.configure(state="disabled")
    def poll(self):
        try:
            while True:
                tag,data=self.messages.get_nowait()
                if tag=="progress":
                    self.status.set(data);self.append(data)
                else:
                    self.running=False;self.btn.configure(state="normal");self.revbtn.configure(state="normal");self.cancelbtn.configure(state="disabled")
                    if tag=="result":
                        self.result=data;self.savebtn.configure(state="normal")
                        capture=data["qa"].get("captured_shots",0)
                        self.status.set(f"MP4・客観QA PASS / 3D撮影 {capture}件 / 実機目視の正式受入は未実施")
                        self.append(json.dumps(data["qa"],ensure_ascii=False,indent=2))
                        self.append("制作履歴: "+data["manifest"])
                        if data["qa"].get("freeze_candidate_shots"):
                            self.append("停止画候補の目視確認が必要です。")
                        self.append("実際のLoL映像の芸術品質・対象追従の正式受入は別工程です。")
                    else:self.status.set("HOLD: 出力未確定");self.append(data)
        except queue.Empty:pass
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
        self.root.destroy()


def main():
    root=tk.Tk();Studio(root);root.mainloop()
