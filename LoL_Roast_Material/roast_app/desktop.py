# -*- coding: utf-8 -*-
"""酷評解説用ハイライト素材アプリの最小GUI。

流れ: ROFL選択 → 対象プレイヤー選択 → スキャン → 保存先選択 →
素材MP4＋イベントJSON出力。台本・声は作らない。素材2ファイルを
Museチャットに投げると、映像を見て酷評解説の最終動画を作る。

モンタージュアプリとは別プロセス・別フォルダで、モンタージュ側
（../LoL_AutoCine）は core / montage_studio の読み取り import のみ。
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk


class RoastMaterialApp:
    def __init__(self, root):
        self.root = root
        root.title("酷評解説用ハイライト素材")
        root.geometry("780x640")
        self.messages = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.rofl_path = None
        self.players = []
        self.selected = None
        self.scan_result = None

        frame = ttk.Frame(root, padding=12)
        frame.pack(fill="both", expand=True)

        ttk.Label(frame, text="1. リプレイ（ROFL）を選ぶ",
                  font=("", 11, "bold")).pack(anchor="w")
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 8))
        self.rofl_btn = ttk.Button(row, text="ROFLを選択して読み込む",
                                   command=self.choose_rofl)
        self.rofl_btn.pack(side="left", padx=(0, 8))
        self.rofl_label = ttk.Label(row, text="未選択", wraplength=520)
        self.rofl_label.pack(side="left")

        ttk.Label(frame, text="2. 対象プレイヤーを1人選ぶ",
                  font=("", 11, "bold")).pack(anchor="w")
        self.player_list = tk.Listbox(frame, height=10, exportselection=False)
        self.player_list.pack(fill="x", pady=(2, 8))
        self.player_list.bind("<<ListboxSelect>>", self.on_player)

        ttk.Label(frame, text="3. スキャンする（キル／デス／アシストを集める）",
                  font=("", 11, "bold")).pack(anchor="w")
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 8))
        self.scan_btn = ttk.Button(row, text="スキャン開始",
                                   command=self.start_scan, state="disabled")
        self.scan_btn.pack(side="left", padx=(0, 8))
        self.scan_label = ttk.Label(row, text="まだスキャンしていません",
                                    wraplength=520)
        self.scan_label.pack(side="left")

        ttk.Label(frame, text="4. 保存先を選んで素材を作る",
                  font=("", 11, "bold")).pack(anchor="w")
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 4))
        self.out_btn = ttk.Button(row, text="保存先フォルダを選択",
                                  command=self.choose_output)
        self.out_btn.pack(side="left", padx=(0, 8))
        self.output_dir = tk.StringVar(value="")
        ttk.Label(row, textvariable=self.output_dir,
                  wraplength=520).pack(side="left")
        row = ttk.Frame(frame); row.pack(fill="x", pady=(4, 8))
        self.produce_btn = ttk.Button(
            row, text="ハイライト素材を作る（撮影）",
            command=self.start_produce, state="disabled")
        self.produce_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = ttk.Button(row, text="停止", command=self.request_stop,
                                   state="disabled")
        self.stop_btn.pack(side="left")

        self.status = tk.StringVar(
            value="ROFLを選んでください。LoLクライアントを起動しておいてください")
        ttk.Label(frame, textvariable=self.status,
                  wraplength=740).pack(anchor="w", pady=(2, 4))
        self.log = tk.Text(frame, height=10, wrap="word")
        self.log.pack(fill="both", expand=True)
        self.root.after(100, self.poll)

    # -- helpers -----------------------------------------------------
    def append(self, line):
        self.log.insert("end", str(line) + "\n")
        self.log.see("end")

    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.rofl_btn.configure(state=state)
        self.out_btn.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.refresh_buttons()

    def refresh_buttons(self):
        self.scan_btn.configure(
            state="normal" if (not self.busy and self.selected is not None)
            else "disabled")
        self.produce_btn.configure(
            state="normal" if (not self.busy
                               and self.selected is not None
                               and self.scan_result is not None
                               and self.output_dir.get().strip())
            else "disabled")

    def request_stop(self):
        self.stop.set()
        self.status.set("停止しています…")

    def worker(self, fn, done_tag):
        def run():
            try:
                self.messages.put((done_tag, fn()))
            except Exception as e:  # GUIにそのまま出す
                self.messages.put(("failed", str(e)))
        threading.Thread(target=run, daemon=True).start()

    # -- step 1: ROFL -------------------------------------------------
    def choose_rofl(self):
        if self.busy:
            return
        try:
            from core.paths import replays_dir
            initial = str(replays_dir())
        except Exception:
            initial = ""
        path = filedialog.askopenfilename(
            title="リプレイ（ROFL）を選択", initialdir=initial,
            filetypes=[("LoL Replay", "*.rofl"), ("すべて", "*.*")])
        if not path:
            return
        self.rofl_path = Path(path)
        self.rofl_label.configure(text=self.rofl_path.name)
        self.players = []
        self.selected = None
        self.scan_result = None
        self.player_list.delete(0, "end")
        self.scan_label.configure(text="まだスキャンしていません")
        self.stop.clear()
        self.set_busy(True)
        self.status.set(f"リプレイを読み込み中…：{self.rofl_path.name}")

        def load():
            from montage_studio.replay_flow import (
                check_replay_prerequisites, fetch_players, launch_replay)
            for ok, message in check_replay_prerequisites():
                self.messages.put(("log", ("✓ " if ok else "！") + message))
            method = launch_replay(self.rofl_path)
            from core.replay_api import ReplayAPI
            api = ReplayAPI()
            try:
                players, warning = fetch_players(api, stop=self.stop)
            finally:
                api.close()
            return players, warning, method

        self.worker(load, "players")

    # -- step 2: player ----------------------------------------------
    def on_player(self, _event=None):
        selection = self.player_list.curselection()
        if not selection:
            return
        idx = selection[0]
        if 0 <= idx < len(self.players):
            self.selected = self.players[idx]
            self.status.set(f"対象：{self.selected.label()}")
            self.append(f"対象を選びました：{self.selected.label()}")
            self.refresh_buttons()

    # -- step 3: scan -------------------------------------------------
    def start_scan(self):
        if self.busy or self.selected is None or self.rofl_path is None:
            return
        self.stop.clear()
        self.set_busy(True)
        self.status.set("スキャン中…（リプレイを8倍速で再生しています）")
        rofl_path = self.rofl_path

        def scan():
            from core.replay_api import ReplayAPI
            from montage_studio.replay_flow import scan_match
            api = ReplayAPI()
            try:
                return scan_match(
                    api,
                    progress=lambda *a: self.messages.put(
                        ("scan_progress", a)),
                    stop=self.stop, rofl_path=rofl_path)
            finally:
                api.close()

        self.worker(scan, "scanned")

    # -- step 4: produce ----------------------------------------------
    def choose_output(self):
        path = filedialog.askdirectory(title="保存先フォルダを選択")
        if path:
            self.output_dir.set(path)
            self.refresh_buttons()

    def start_produce(self):
        if self.busy:
            return
        if self.selected is None or self.scan_result is None:
            messagebox.showwarning(
                "酷評素材", "対象を選んでスキャンしてから押してください")
            return
        if not self.output_dir.get().strip():
            messagebox.showwarning("酷評素材", "保存先フォルダを選択してください")
            return
        if not messagebox.askyesno(
                "酷評素材の撮影",
                "リプレイのカメラを対象追従に設定して、"
                "キル／デス／アシスト全場面を撮影します。"
                "LoLのリプレイを開いたままにしてください。\n続けますか？"):
            return
        self.stop.clear()
        self.set_busy(True)
        self.status.set("撮影中…")
        player, players = self.selected, list(self.players)
        scan_result, output_dir = self.scan_result, self.output_dir.get()

        def produce():
            from core.replay_api import ReplayAPI
            from .material import produce_material
            api = ReplayAPI()
            try:
                return produce_material(
                    api, player, players, scan_result, output_dir,
                    progress=lambda line: self.messages.put(("log", line)),
                    stop=self.stop)
            finally:
                api.close()

        self.worker(produce, "produced")

    # -- message pump ---------------------------------------------------
    def poll(self):
        try:
            while True:
                tag, data = self.messages.get_nowait()
                if tag == "log":
                    self.status.set(data)
                    self.append(data)
                elif tag == "players":
                    players, warning, method = data
                    self.players = players
                    self.player_list.delete(0, "end")
                    for player in players:
                        self.player_list.insert("end", player.label())
                    self.set_busy(False)
                    self.status.set("対象を1人クリックして選んでください")
                    self.append(f"リプレイを読み込みました（{method}）")
                    if warning:
                        self.append(warning)
                elif tag == "scan_progress":
                    if data:
                        self.status.set(f"スキャン中… {data[0]:.0f}%")
                elif tag == "scanned":
                    self.scan_result = data
                    self.set_busy(False)
                    note = "（保存済みスキャンを再利用）" \
                        if getattr(data, "reused", False) else ""
                    self.scan_label.configure(
                        text=f"スキャン完了：{len(data.events)}件のイベント{note}")
                    self.status.set("保存先を選んで素材を作ってください")
                    self.append(self.scan_label.cget("text"))
                elif tag == "produced":
                    self.set_busy(False)
                    msg = (f"酷評素材ができました：{data['kills']}キル"
                           f"{data['deaths']}デス{data['assists']}アシスト／"
                           f"{data['segments']}場面\n"
                           f"素材MP4：{data['material']}\n"
                           f"イベントJSON：{data['events']}\n"
                           "この2つをClaudeチャットに投げてください。"
                           "映像を見て酷評台本・声・字幕付き最終動画を作ります")
                    self.status.set(msg)
                    self.append(msg)
                    messagebox.showinfo("酷評素材", msg)
                elif tag == "failed":
                    self.set_busy(False)
                    self.status.set(f"失敗しました：{data}")
                    self.append(f"失敗しました：{data}")
                    messagebox.showwarning("酷評素材", str(data))
        except queue.Empty:
            pass
        self.root.after(100, self.poll)


def main():
    root = tk.Tk()
    RoastMaterialApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
