# -*- coding: utf-8 -*-
"""酷評解説用ハイライト素材アプリの最小GUI。

流れ: LoLでリプレイを開く → このアプリが起動中のリプレイを自動で
読み取る（.rofl選択は不要）→ キャラ選択 → 作成ボタン1回で
スキャン→撮影→素材MP4＋イベントJSON出力まで全自動
（保存先は既定フォルダを自動作成）。台本・声は作らない。
素材2ファイルをClaudeチャットに投げると、映像を見て酷評解説の
最終動画を作る。手動で.roflを選ぶ道は補助として残す。

モンタージュアプリとは別プロセス・別フォルダで、モンタージュ側
（../LoL_AutoCine）は core / montage_studio の読み取り import のみ。
"""
from __future__ import annotations

import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

AUTO_NONE_MESSAGE = (
    "リプレイが開いていません。LoLでリプレイを開いて（再生して）から、"
    "「開いているリプレイを読み取る」をもう一度押してください")


def default_output_dir():
    """既定の保存先。作成時に自動でフォルダを作る。"""
    return Path.home() / "Documents" / "RoastMaterial"


def auto_replay_action(found):
    """Decide what to do with detect_current_replay()'s result.

    Returns ("load", basis_text) when a replay is open in the client
    (the .rofl file may or may not be identified -- the live replay
    itself is what gets scanned/filmed), or ("none", guidance) when
    no replay is open.  The newest .rofl on disk is never loaded
    behind the user's back: the open replay is the source.
    """
    if not found or not found.get("running"):
        return "none", AUTO_NONE_MESSAGE
    if found.get("rofl_path") and found.get("basis") == "lcu_game_id":
        return "load", "試合IDで特定"
    if found.get("rofl_path"):
        return "load", "開いているリプレイ（ファイルは最新候補）"
    return "load", "開いているリプレイ（ファイル未特定）"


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

        ttk.Label(frame, text="1. 開いているリプレイを読み取る"
                              "（.rofl選択は不要）",
                  font=("", 11, "bold")).pack(anchor="w")
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 8))
        self.auto_btn = ttk.Button(row, text="開いているリプレイを読み取る",
                                   command=self.auto_load_replay)
        self.auto_btn.pack(side="left", padx=(0, 8))
        self.rofl_btn = ttk.Button(row, text="手動でROFLを選ぶ（補助）",
                                   command=self.choose_rofl)
        self.rofl_btn.pack(side="left", padx=(0, 8))
        self.rofl_label = ttk.Label(row, text="未読み取り", wraplength=420)
        self.rofl_label.pack(side="left")

        ttk.Label(frame, text="2. 対象プレイヤーを1人選ぶ",
                  font=("", 11, "bold")).pack(anchor="w")
        self.player_list = tk.Listbox(frame, height=10, exportselection=False)
        self.player_list.pack(fill="x", pady=(2, 8))
        self.player_list.bind("<<ListboxSelect>>", self.on_player)

        ttk.Label(frame, text="3. ハイライト素材を作る"
                              "（スキャン→撮影→出力まで全自動）",
                  font=("", 11, "bold")).pack(anchor="w")
        self.scan_label = ttk.Label(frame, text="まだスキャンしていません",
                                    wraplength=700)
        self.scan_label.pack(anchor="w", pady=(2, 4))
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 4))
        self.create_btn = ttk.Button(
            row, text="ハイライト素材を作成（全自動）",
            command=self.start_create, state="disabled")
        self.create_btn.pack(side="left", padx=(0, 8))
        self.stop_btn = ttk.Button(row, text="停止", command=self.request_stop,
                                   state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 8))
        self.out_btn = ttk.Button(row, text="保存先を変更（任意）",
                                  command=self.choose_output)
        self.out_btn.pack(side="left", padx=(0, 8))
        self.retry_btn = ttk.Button(
            row, text="撮影済みクリップの結合だけ再試行",
            command=self.start_retry_assemble)
        self.retry_btn.pack(side="left")
        # 保存先は既定フォルダを自動作成。選択操作は挟まない。
        self.output_dir = tk.StringVar(value=str(default_output_dir()))
        ttk.Label(frame, textvariable=self.output_dir,
                  wraplength=700).pack(anchor="w", pady=(0, 8))

        self.status = tk.StringVar(
            value="LoLでリプレイを開いておいてください。"
                  "開いているリプレイを自動で読み取ります")
        ttk.Label(frame, textvariable=self.status,
                  wraplength=740).pack(anchor="w", pady=(2, 4))
        self.log = tk.Text(frame, height=10, wrap="word")
        self.log.pack(fill="both", expand=True)
        self.root.after(100, self.poll)
        # 主導線: 起動したら開いているリプレイを自動で読み取る。
        self.root.after(300, self.auto_load_replay)

    # -- helpers -----------------------------------------------------
    def append(self, line):
        self.log.insert("end", str(line) + "\n")
        self.log.see("end")

    def set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        self.auto_btn.configure(state=state)
        self.rofl_btn.configure(state=state)
        self.out_btn.configure(state=state)
        self.retry_btn.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.refresh_buttons()

    def refresh_buttons(self):
        self.create_btn.configure(
            state="normal" if (not self.busy and self.selected is not None)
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

    # -- step 1: replay (auto from the open replay; manual is aux) ----
    def _reset_for_load(self):
        self.players = []
        self.selected = None
        self.scan_result = None
        self.player_list.delete(0, "end")
        self.scan_label.configure(text="まだスキャンしていません")
        self.stop.clear()

    def auto_load_replay(self):
        """Read the replay already open in the LoL client.

        Reuses the montage side's detect_current_replay (import
        only; montage files are never modified).  No .rofl pick
        needed.  When nothing is open, say so plainly instead of
        silently loading some other file.
        """
        if self.busy:
            return
        self._reset_for_load()
        self.rofl_path = None
        self.rofl_label.configure(text="確認中…")
        self.set_busy(True)
        self.status.set("開いているリプレイを確認中…")

        def load():
            from montage_studio.replay_flow import (
                detect_current_replay, fetch_players)
            found = detect_current_replay()
            action, basis = auto_replay_action(found)
            if action == "none":
                return ("none", basis)
            rofl = found.get("rofl_path")
            from core.replay_api import ReplayAPI
            api = ReplayAPI()
            try:
                players, warning = fetch_players(api, stop=self.stop)
            finally:
                api.close()
            return ("loaded", players, warning, basis, rofl)

        self.worker(load, "auto_replay")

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
        self._reset_for_load()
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
            return players, warning, method, str(self.rofl_path)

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
        # rofl_path may be None when the open replay's file could not
        # be identified; the live replay is scanned either way (the
        # path only enables the saved-scan cache).
        if self.busy or self.selected is None:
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

    def start_create(self):
        """キャラ選択後ワンボタン: スキャン→撮影→出力まで全自動。"""
        if self.busy:
            return
        if self.selected is None:
            messagebox.showwarning(
                "酷評素材", "対象プレイヤーを1人選んでから押してください")
            return
        if not messagebox.askyesno(
                "酷評素材の作成",
                "スキャンから撮影、素材MP4＋イベントJSONの出力まで"
                "自動でやります。オートカメラ（俯瞰）で対象を追従して、"
                "キル／デス／アシスト全場面を撮影します。"
                "LoLのリプレイを開いたままにしてください。\n続けますか？"):
            return
        self.stop.clear()
        self.set_busy(True)
        self.status.set("作成中…（スキャン→撮影→出力、全自動）")
        player, players = self.selected, list(self.players)
        scan_result, rofl_path = self.scan_result, self.rofl_path
        output_dir = self.output_dir.get().strip() or str(default_output_dir())

        def create():
            from core.replay_api import ReplayAPI
            from montage_studio.replay_flow import scan_match
            from .material import produce_material
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            api = ReplayAPI()
            try:
                result = scan_result
                if result is None:
                    self.messages.put(
                        ("log", "スキャン中…（リプレイを8倍速で再生しています）"))
                    result = scan_match(
                        api,
                        progress=lambda *a: self.messages.put(
                            ("scan_progress", a)),
                        stop=self.stop, rofl_path=rofl_path)
                    self.messages.put(("scan_done_auto", result))
                self.messages.put(("log", "撮影中…"))
                return produce_material(
                    api, player, players, result, output_dir,
                    progress=lambda line: self.messages.put(("log", line)),
                    stop=self.stop)
            finally:
                api.close()

        self.worker(create, "produced")

    def start_retry_assemble(self):
        """結合で失敗した撮影済みクリップを、再撮影なしで結合だけ再試行。"""
        if self.busy:
            return
        self.stop.clear()
        self.set_busy(True)
        self.status.set("撮影済みクリップを探して結合を再試行中…")
        output_dir = self.output_dir.get().strip() or str(default_output_dir())

        def retry():
            from .material import find_retry_folder, reassemble
            root = find_retry_folder(output_dir)
            if root is None:
                raise RuntimeError(
                    "結合待ちの撮影済みクリップが見つかりませんでした"
                    f"（{output_dir} の *_roast フォルダを確認してください）")
            self.messages.put(
                ("log", f"撮影済みクリップを結合します：{root}"))
            return reassemble(
                root,
                progress=lambda line: self.messages.put(("log", line)))

        self.worker(retry, "produced")

    # 旧名（互換）
    start_produce = start_create

    def _apply_players(self, players, warning, message):
        self.players = players
        self.player_list.delete(0, "end")
        for player in players:
            self.player_list.insert("end", player.label())
        self.set_busy(False)
        self.status.set("対象プレイヤーを1人選んで、"
                        "「ハイライト素材を作成（全自動）」を押してください")
        self.append(message)
        if warning:
            self.append(warning)

    # -- message pump ---------------------------------------------------
    def poll(self):
        try:
            while True:
                tag, data = self.messages.get_nowait()
                if tag == "log":
                    self.status.set(data)
                    self.append(data)
                elif tag == "players":
                    players, warning, method, rofl = data
                    self._apply_players(players, warning,
                                        f"リプレイを読み込みました（{method}）")
                elif tag == "auto_replay":
                    if data[0] == "none":
                        self.set_busy(False)
                        self.rofl_label.configure(text="未読み取り")
                        self.status.set(data[1])
                        self.append(data[1])
                    else:
                        _loaded, players, warning, basis, rofl = data
                        self.rofl_path = Path(rofl) if rofl else None
                        self.rofl_label.configure(
                            text=self.rofl_path.name if self.rofl_path
                            else "開いているリプレイ")
                        self._apply_players(
                            players, warning,
                            f"開いているリプレイを自動で読み取りました"
                            f"（{basis}）／{len(players)}人")
                elif tag == "scan_done_auto":
                    self.scan_result = data
                    self.scan_label.configure(
                        text=f"スキャン完了：{len(data.events)}件のイベント")
                    self.append(self.scan_label.cget("text"))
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
