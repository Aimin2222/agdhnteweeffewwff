# -*- coding: utf-8 -*-
"""酷評解説用ハイライト素材アプリの最小GUI。

流れ: LoLでリプレイを開く → このアプリが起動中のリプレイを自動で
読み取る（.rofl選択は不要）→ キャラ選択 → 作成ボタン1回で
スキャン→撮影→素材MP4＋イベントJSON出力まで全自動
（保存先は既定フォルダを自動作成）。台本・声は作らない。
素材2ファイルをClaudeチャットに投げると、映像を見て酷評解説の
最終動画を作る。
独立アプリ: リプレイAPI通信・スキャン・撮影・結合はすべて
このフォルダ内の自前コードで完結する。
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
    """Decide what to do with detect_open_replay()'s result.

    ("load", basis) when a replay is open in the client, else
    ("none", guidance).  The open replay itself is the source;
    no .rofl file is ever picked or identified.
    """
    if not found or not found.get("running"):
        return "none", AUTO_NONE_MESSAGE
    return "load", "開いているリプレイ"


class RoastMaterialApp:
    def __init__(self, root):
        self.root = root
        root.title("酷評・フル解説用素材")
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
        self.rofl_label = ttk.Label(row, text="未読み取り", wraplength=420)
        self.rofl_label.pack(side="left")

        ttk.Label(frame, text="2. 対象プレイヤーを1人選ぶ",
                  font=("", 11, "bold")).pack(anchor="w")
        self.player_list = tk.Listbox(frame, height=10, exportselection=False)
        self.player_list.pack(fill="x", pady=(2, 8))
        self.player_list.bind("<<ListboxSelect>>", self.on_player)

        ttk.Label(frame, text="3. 素材を作る"
                              "（スキャン→撮影→出力まで全自動）",
                  font=("", 11, "bold")).pack(anchor="w")
        self.scan_label = ttk.Label(frame, text="まだスキャンしていません",
                                    wraplength=700)
        self.scan_label.pack(anchor="w", pady=(2, 4))
        row = ttk.Frame(frame); row.pack(fill="x", pady=(2, 4))
        self.full_btn = ttk.Button(
            row, text="フル解説素材を作成（全自動）",
            command=self.start_full_create, state="disabled")
        self.full_btn.pack(side="left", padx=(0, 8))
        self.create_btn = ttk.Button(
            row, text="ハイライト素材を作成",
            command=self.start_create, state="disabled")
        self.create_btn.pack(side="left", padx=(0, 8))
        self.test_btn = ttk.Button(
            row, text="テスト：1場面だけ作成",
            command=self.start_test_create, state="disabled")
        self.test_btn.pack(side="left", padx=(0, 8))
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
        srow = ttk.Frame(frame); srow.pack(fill="x", pady=(2, 4))
        ttk.Label(srow, text="フル撮影速度：").pack(side="left")
        self.speed_var = tk.StringVar(value="8倍速（実効7.5fps）")
        self.speed_box = ttk.Combobox(
            srow, textvariable=self.speed_var, state="readonly",
            width=22,
            values=("1倍速（実効60fps）", "2倍速（実効30fps）",
                    "4倍速（実効15fps）", "8倍速（実効7.5fps）"))
        self.speed_box.pack(side="left", padx=(0, 8))
        ttk.Label(
            srow,
            text="速いほど撮影は短いが動きは粗くなります。"
                 "出力は等速に戻します（動画時刻＝試合時刻）",
            wraplength=420).pack(side="left")
        # 保存先は既定フォルダを自動作成。選択操作は挟まない。
        self.output_dir = tk.StringVar(value=str(default_output_dir()))
        ttk.Label(frame, textvariable=self.output_dir,
                  wraplength=700).pack(anchor="w", pady=(0, 8))

        self.status = tk.StringVar(
            value="LoLでリプレイを開いておいてください。"
                  "開いているリプレイを自動で読み取ります")
        ttk.Label(frame, textvariable=self.status,
                  wraplength=740).pack(anchor="w", pady=(2, 4))
        # Overall progress gauge + rough remaining time (Aimin:
        # ゲージつけてどのぐらいで終わるのか可視化して).
        self.progress_bar = ttk.Progressbar(
            frame, orient="horizontal", mode="determinate",
            maximum=100.0, value=0.0)
        self.progress_bar.pack(fill="x", pady=(0, 2))
        self.progress_label = tk.StringVar(value="進捗 0%")
        ttk.Label(frame, textvariable=self.progress_label).pack(
            anchor="w", pady=(0, 4))
        self._progress_started = None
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
        self.out_btn.configure(state=state)
        self.retry_btn.configure(state=state)
        self.stop_btn.configure(state="normal" if busy else "disabled")
        self.refresh_buttons()

    def refresh_buttons(self):
        state = ("normal"
                 if (not self.busy and self.selected is not None)
                 else "disabled")
        self.full_btn.configure(state=state)
        self.create_btn.configure(state=state)
        self.test_btn.configure(state=state)

    def set_progress(self, percent):
        """Gauge + ETA from elapsed time (rough, labelled as such)."""
        import time as _time
        percent = max(0.0, min(100.0, float(percent)))
        if self._progress_started is None or percent <= 0:
            self._progress_started = _time.monotonic()
        self.progress_bar.configure(value=percent)
        eta = ""
        if 1.0 < percent < 100.0:
            elapsed = _time.monotonic() - self._progress_started
            remain = elapsed * (100.0 - percent) / percent
            eta = f"／残り目安 約{remain / 60:.1f}分"
        elif percent >= 100.0:
            eta = "／完了"
        self.progress_label.set(f"進捗 {percent:.0f}%{eta}")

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

        Own detect_open_replay against the local replay API.
        No .rofl pick needed.  When nothing is open, say so
        plainly instead of silently loading some other file.
        """
        if self.busy:
            return
        self._reset_for_load()
        self.rofl_path = None
        self.rofl_label.configure(text="確認中…")
        self.set_busy(True)
        self.status.set("開いているリプレイを確認中…")

        def load():
            from .replay_api import (ReplayAPI, detect_open_replay,
                                     fetch_players)
            found = detect_open_replay()
            action, basis = auto_replay_action(found)
            if action == "none":
                return ("none", basis)
            api = ReplayAPI()
            try:
                players, warning = fetch_players(api, stop=self.stop)
            finally:
                api.close()
            return ("loaded", players, warning, basis, None)

        self.worker(load, "auto_replay")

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
            from .replay_api import ReplayAPI, scan_match
            api = ReplayAPI()
            try:
                return scan_match(
                    api,
                    progress=lambda *a: self.messages.put(
                        ("scan_progress", a)),
                    stop=self.stop)
            finally:
                api.close()

        self.worker(scan, "scanned")

    # -- step 4: produce ----------------------------------------------
    def choose_output(self):
        path = filedialog.askdirectory(title="保存先フォルダを選択")
        if path:
            self.output_dir.set(path)
            self.refresh_buttons()

    def capture_speed(self):
        text = self.speed_var.get()
        for value in (1.0, 2.0, 4.0, 8.0):
            if text.startswith(f"{value:g}倍速"):
                return value
        return 8.0

    def start_full_create(self):
        """フル解説用: 選択キャラ固定＋スキャンと録画を同時実行。"""
        self.start_create(full_mode=True)

    def start_test_create(self):
        """テスト用: 最初の1場面だけ撮影してカメラ固定を確認する。"""
        self.start_create(test_mode=True)

    def start_create(self, test_mode=False, full_mode=False):
        """キャラ選択後ワンボタン: スキャン→撮影→出力まで全自動。

        test_mode=True のときは最初の1場面だけ撮影する
        （カメラ固定が効くかの確認用、Aimin 2026-12-14）。
        """
        if self.busy:
            return
        if self.selected is None:
            messagebox.showwarning(
                "酷評素材", "対象プレイヤーを1人選んでから押してください")
            return
        speed = self.capture_speed()
        if full_mode:
            confirm = (
                "フル解説用に、選んだキャラにカメラ固定して、"
                "スキャンと録画を同時に行います（一度だけ再生）"
                f"（{speed:g}倍速撮影、出力は等速に戻します。"
                "動画時刻＝試合時刻）。スキャン結果はイベント"
                "JSONに記録します。"
                "LoLのリプレイを開いたままにしてください。"
                "\n続けますか？")
        elif test_mode:
            confirm = (
                "テスト用に、最初の1場面だけ撮影します。"
                "カメラ固定が効いて対象を追い続けるか確認できます。"
                "LoLのリプレイを開いたままにしてください。"
                "\n続けますか？")
        else:
            confirm = (
                "スキャンから撮影、素材MP4＋イベントJSONの出力まで"
                "自動でやります。オートカメラ（俯瞰）で対象を追従して、"
                "キル／デス／アシスト全場面を撮影します。"
                "LoLのリプレイを開いたままにしてください。"
                "\n続けますか？")
        if not messagebox.askyesno("酷評素材の作成", confirm):
            return
        self.stop.clear()
        self.set_busy(True)
        self._progress_started = None
        self.set_progress(0.0)
        self.status.set(
            "テスト作成中…（1場面だけ撮影）" if test_mode else
            "フル解説素材を作成中…（キャラ固定＋スキャン・録画同時）"
            if full_mode else
            "作成中…（スキャン→撮影→出力、全自動）")
        player, players = self.selected, list(self.players)
        scan_result, rofl_path = self.scan_result, self.rofl_path
        output_dir = self.output_dir.get().strip() or str(default_output_dir())

        def create():
            from .replay_api import ReplayAPI, scan_match
            from .material import produce_full_material, produce_material
            Path(output_dir).mkdir(parents=True, exist_ok=True)
            api = ReplayAPI()
            try:
                result = scan_result
                if full_mode and result is None:
                    # Single pass: produce_full_material polls
                    # events/timeline while recording, so no
                    # separate scan playback happens here.
                    self.messages.put(
                        ("log", "スキャンと録画を同時に行います"
                                "（選択キャラにカメラ固定）"))
                elif result is None:
                    self.messages.put(
                        ("log", "スキャン中…（リプレイを8倍速で再生しています）"))
                    result = scan_match(
                        api,
                        progress=lambda *a: self.messages.put(
                            ("scan_progress", a)),
                        stop=self.stop)
                    self.messages.put(("scan_done_auto", result))
                if not full_mode:
                    self.messages.put(("log", "撮影中…"))
                if full_mode:
                    return produce_full_material(
                        api, player, players, result, output_dir,
                        progress=lambda line: self.messages.put(
                            ("log", line)),
                        stop=self.stop, capture_speed=speed,
                        progress_percent=lambda pct: self.messages.put(
                            ("progress", pct)))
                return produce_material(
                    api, player, players, result, output_dir,
                    progress=lambda line: self.messages.put(("log", line)),
                    stop=self.stop, test_mode=test_mode,
                    progress_percent=lambda pct: self.messages.put(
                        ("progress", pct)))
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
                        "「フル解説素材を作成（全自動）」を押してください")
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
                elif tag == "progress":
                    self.set_progress(data)
                elif tag == "scan_progress":
                    if data:
                        self.status.set(f"スキャン中… {data[0]:.0f}%")
                        # Scan is the first 10% of the whole job.
                        self.set_progress(data[0] * 0.1)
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
                    if data.get("scan_result") is not None:
                        self.scan_result = data["scan_result"]
                        self.scan_label.configure(
                            text="スキャン完了："
                            f"{len(self.scan_result.events)}件のイベント")
                    self.set_busy(False)
                    self.set_progress(100.0)
                    head = ("テスト素材（1場面）ができました"
                            if data.get("test_mode") else
                            "フル解説素材ができました"
                            if data.get("mode") == "full"
                            else "酷評素材ができました")
                    msg = (f"{head}：{data['kills']}キル"
                           f"{data['deaths']}デス{data['assists']}アシスト／"
                           f"{data['segments']}"
                           f"{'分割' if data.get('mode') == 'full' else '場面'}\n"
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
