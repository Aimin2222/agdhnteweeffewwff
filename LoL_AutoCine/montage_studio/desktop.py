"""Independent Japanese preview UI; no legacy UI, Task or replay API changes."""
from __future__ import annotations

import json
import queue
import threading
import tkinter as tk
from tkinter import filedialog, ttk, messagebox

from .project import create, load_json


def project_from_fields(values):
    """Pure UI boundary; snapshot only on the Tk main thread."""
    required=("recording","music","events_json","aliases")
    if any(not values.get(k,"").strip() for k in required):
        raise ValueError("録画・楽曲・イベントJSON・対象名が必要です")
    project={"schema":"AC_MONTAGE_PROJECT_V1",
        **{k:values[k].strip() for k in ("recording","music","events_json")},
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
        root.title("AutoCine | Montage Studio（先行試験版）")
        root.geometry("920x770");root.minsize(760,650);root.protocol("WM_DELETE_WINDOW",self.close)
        self.messages=queue.Queue();self.running=False;self.result=None
        self.fields={k:tk.StringVar(value="0" if k=="music_start" else "") for k in (
            "recording","replay","music","reference","events_json","aliases","match0","video0","match1","video1","music_start","music_duration","output","clock_roi","clock_start","clock_end")}
        self.deaths=tk.BooleanVar(value=False)
        self.auto_clock=tk.BooleanVar(value=False)
        self.same_match=tk.BooleanVar(value=False)
        self.status=tk.StringVar(value="素材を登録してください")
        p=ttk.Frame(root,padding=(18,12));p.pack(fill="both",expand=True)
        ttk.Label(p,text="Montage Studio",font=("Segoe UI",22,"bold")).pack(anchor="w")
        ttk.Label(p,text="録画プレビュー · 1080p / 60FPS · ローカル処理").pack(anchor="w",pady=(0,8))
        ttk.Label(p,text="先行試験版：ROFL撮影は未接続です。既存スキャンのイベントJSONと手動同期またはローカル時計OCRで編集できます。",
                  wraplength=740).pack(anchor="w",pady=(0,8))
        files=ttk.LabelFrame(p,text="01   素材登録",padding=8);files.pack(fill="x")
        rows=(("recording","実プレイ動画",(("動画","*.mp4 *.mkv *.mov *.avi *.webm"),)),
              ("replay","リプレイ（登録のみ）",(("ROFL","*.rofl"),)),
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
        actions=ttk.Frame(p);actions.pack(fill="x",pady=8)
        self.savebtn=ttk.Button(actions,text="計画・QA保存",command=self.save_result,state="disabled")
        self.savebtn.pack(side="right",padx=(8,0))
        self.btn=ttk.Button(actions,text="Montage制作開始（録画プレビュー）",command=self.start)
        self.btn.pack(side="left",fill="x",expand=True)
        ttk.Label(p,textvariable=self.status,wraplength=760).pack(anchor="w")
        self.log=tk.Text(p,height=7,wrap="word",state="disabled");self.log.pack(fill="both",expand=True,pady=(6,0))
        root.after(150,self.poll)

    def toggle_clock(self):
        for widget in self.clock_widgets:
            if self.auto_clock.get():widget.grid()
            else:widget.grid_remove()

    def pick(self,key,types):
        v=filedialog.askopenfilename(filetypes=[*types,("すべて","*.*")])
        if v:self.fields[key].set(v)
    def pick_output(self):
        v=filedialog.asksaveasfilename(defaultextension=".mp4",filetypes=[("MP4","*.mp4")],confirmoverwrite=False)
        if v:self.fields["output"].set(v)
    def start(self):
        if self.running:return
        values={k:v.get() for k,v in self.fields.items()}
        values["include_deaths"]=self.deaths.get()
        values["auto_clock"]=self.auto_clock.get()
        values["same_match"]=self.same_match.get()
        try:
            project=project_from_fields(values)
            if not values["output"]:raise ValueError("新規出力先を選択してください")
        except (ValueError,TypeError) as e:
            messagebox.showwarning("入力不足",str(e));return
        self.running=True;self.btn.configure(state="disabled");self.savebtn.configure(state="disabled")
        self.result=None;self.status.set("素材を確認しています")
        def worker():
            try:self.messages.put(("result",create(project,values["output"],progress=lambda s:self.messages.put(("progress",s)))))
            except Exception as e:self.messages.put(("error",str(e)))
        threading.Thread(target=worker,daemon=False).start()
    def append(self,msg):
        self.log.configure(state="normal");self.log.insert("end",msg+"\n");self.log.see("end");self.log.configure(state="disabled")
    def poll(self):
        try:
            while True:
                tag,data=self.messages.get_nowait()
                if tag=="progress":
                    self.status.set(data);self.append(data)
                else:
                    self.running=False;self.btn.configure(state="normal")
                    if tag=="result":
                        self.result=data;self.savebtn.configure(state="normal")
                        self.status.set("録画プレビュー出力・客観QA PASS / 実LoL撮影未検証")
                        self.append(json.dumps(data["plan"]["sync_analysis"],ensure_ascii=False,indent=2))
                        self.append(json.dumps(data["qa"],ensure_ascii=False,indent=2))
                        handoff=data["plan"].get("capture_handoff",{})
                        requests=handoff.get("shots",[])
                        ready=sum(s["status"]=="WAIT_LIVE_EVIDENCE" for s in requests)
                        hold=sum(s["status"]=="HOLD_CAPTURE_PROPOSAL" for s in requests)
                        self.append(f"3D撮影計画: {len(requests)}件 / 実機証拠待ち {ready}件 / "
                                    f"ROFL登録待ち {len(requests)-ready-hold}件 / HOLD {hold}件（撮影なし）")
                        self.append("実機撮影・正式品質受入は未完了です。")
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
