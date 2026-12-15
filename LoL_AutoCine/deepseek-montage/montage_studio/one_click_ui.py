"""Simplified one-click UI (fix85)."""
from __future__ import annotations

import sys
import threading
import traceback
from pathlib import Path


def _ensure_utf8_stdio():
    # Windows(cp932)でも ² や絵文字の print で落ちないようにする。
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_stdio()

try:
    from PySide6.QtCore import Qt, QObject, Signal, QTimer
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QLabel, QPushButton, QProgressBar, QTextEdit, QMessageBox,
        QFileDialog, QCheckBox)
except ImportError:
    from PyQt5.QtCore import Qt, QObject, pyqtSignal as Signal, QTimer
    from PyQt5.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QLabel, QPushButton, QProgressBar, QTextEdit, QMessageBox,
        QFileDialog, QCheckBox)


STYLESHEET = """
QMainWindow, QWidget {
    background-color: #f0f0f0; color: #000000;
    font-family: "Yu Gothic UI", "Segoe UI", sans-serif;
    font-size: 14px;
}
QLabel#header {
    color: #000000; font-size: 22px; font-weight: 700;
    padding: 8px 4px;
}
QLabel#fileDisplay {
    color: #666666; padding: 10px;
    background-color: #ffffff;
    border: 1px solid #c0c0c0; border-radius: 6px;
}
QLabel#fileDisplay[filled="true"] {
    color: #000000; border-color: #2f6fb2;
}
QPushButton#generateButton {
    background-color: #f0f0f0; color: #000000;
    font-size: 16px; font-weight: 700;
    padding: 14px 32px; border: 1px solid #adadad;
    border-radius: 6px;
}
QPushButton#generateButton:hover { background-color: #e5f1fb; }
QPushButton#generateButton:disabled {
    background-color: #f0f0f0; color: #a0a0a0;
}
QLabel#aiBadge {
    border-radius: 12px; padding: 4px 12px;
    font-size: 11px; font-weight: 600;
}
QLabel#aiBadge[state="ready"] {
    color: #137333; background-color: #e6f4ea;
    border: 1px solid #137333;
}
QLabel#aiBadge[state="not_ready"] {
    color: #b06000; background-color: #fef7e0;
    border: 1px solid #b06000;
}
QLabel#aiBadge[state="disabled"],
QLabel#aiBadge[state="checking"] {
    color: #666666; background-color: #ffffff;
    border: 1px solid #c0c0c0;
}
QProgressBar {
    background-color: #ffffff; border: 1px solid #c0c0c0;
    border-radius: 4px; text-align: center;
    color: #000000; height: 20px; font-size: 11px;
}
QProgressBar::chunk {
    background-color: #2f6fb2; border-radius: 3px;
}
QLabel#phaseLabel {
    color: #000000; font-size: 13px; padding: 4px;
}
QTextEdit {
    background-color: #ffffff; border: 1px solid #c0c0c0;
    border-radius: 4px; color: #000000;
    font-family: "Consolas", monospace; font-size: 10px;
    padding: 6px;
}
QCheckBox { color: #000000; font-size: 11px; }
"""


PHASE_MAP = [
    ("Checking music duration", "🔍 音楽の長さを確認中"),
    ("Analyzing music", "🎵 音楽を解析中"),
    ("Extracting replay events", "🎮 リプレイを解析中"),
    ("Selecting music segment", "🎼 音楽区間を選択中"),
    ("Planning shots", "📋 ショットを計画中"),
    ("AI director", "🤖 AI演出判断中"),
    ("Solving camera", "📷 カメラを解決中"),
    ("Rendering final MP4", "🎬 レンダリング中"),
    ("[RENDER]", "🎬 レンダリング中"),
    ("xfade transitions", "✨ トランジション処理中"),
    ("applying post-xfade", "✨ グレーディング中"),
    ("mixing BGM", "🎧 音声をミックス中"),
    ("[CRITIC]", "🔍 VLM評価中"),
    ("Timings:", "✅ 完了"),
]


class FileSlot(QLabel):
    fileChanged = Signal(str)

    def __init__(self, label, filters, placeholder):
        super().__init__(placeholder)
        self._path = ""
        self._filters = filters
        self._placeholder = placeholder
        self._label = label
        self.manual = False
        self.setObjectName("fileDisplay")
        self.setAlignment(Qt.AlignCenter)
        self.setAcceptDrops(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(52)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._open()

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        if paths:
            self._set(paths[0])

    def _open(self):
        start = str(Path(self._path).parent) if self._path else ""
        path, _ = QFileDialog.getOpenFileName(
            self, f"{self._label}を選択", start, self._filters)
        if path:
            self._set(path)

    def _set(self, path, manual=True, note=""):
        self._path = path
        self.manual = manual
        suffix = f"（{note}）" if note else ""
        self.setText(f"{self._label}{suffix}: {Path(path).name}")
        self.setToolTip(path)
        self.setProperty("filled", True)
        self.style().unpolish(self)
        self.style().polish(self)
        self.fileChanged.emit(path)

    def path(self):
        return self._path


class DirSlot(FileSlot):
    """保存場所（フォルダー）選択スロット。"""

    def __init__(self):
        super().__init__(
            "保存場所", "",
            "💾 保存場所を選ぶ（クリック／フォルダーをドロップ）")

    def _open(self):
        start = self._path or str(Path.home())
        path = QFileDialog.getExistingDirectory(
            self, "保存場所を選択", start)
        if path:
            self._set(path)

    def dropEvent(self, event):
        paths = [u.toLocalFile() for u in event.mimeData().urls()]
        if paths:
            p = Path(paths[0])
            self._set(str(p if p.is_dir() else p.parent))

    def _set(self, path, manual=True, note=""):
        self._path = path
        self.manual = manual
        self.setText(f"保存場所: {path}")
        self.setToolTip(path)
        self.setProperty("filled", True)
        self.style().unpolish(self)
        self.style().polish(self)
        self.fileChanged.emit(path)


class PipelineWorker(QObject):
    progress = Signal(str)
    phase = Signal(str)
    finished = Signal(dict)
    failed = Signal(str)

    def __init__(self, replay, recording, music, output, config):
        super().__init__()
        self.replay = replay
        self.recording = recording
        self.music = music
        self.output = output
        self.config = config

    def run(self):
        try:
            from .one_click import one_click_pipeline

            def progress_cb(msg):
                self.progress.emit(msg)
                stripped = msg.strip()
                for prefix, label in PHASE_MAP:
                    if stripped.startswith(prefix):
                        self.phase.emit(label)
                        return

            result = one_click_pipeline(
                replay_path=self.replay,
                recording_path=self.recording,
                audio_file=self.music,
                out_mp4=self.output,
                config=self.config,
                progress=progress_cb)
            self.finished.emit(result)
        except Exception as exc:
            self.failed.emit(
                f"{type(exc).__name__}: {exc}\n"
                f"{traceback.format_exc()}")


class AIStatusWorker(QObject):
    status = Signal(dict)

    def run(self):
        try:
            from .ai_director import (
                status, AI_DIRECTOR_ENABLED, AI_MODEL)
            s = status()
            s["enabled"] = AI_DIRECTOR_ENABLED
            s["checked_model"] = AI_MODEL
            self.status.emit(s)
        except Exception as exc:
            self.status.emit({
                "available": False, "enabled": False,
                "error": f"{type(exc).__name__}: {exc}"})


class ReplayDetectWorker(QObject):
    detected = Signal(dict)

    def run(self):
        try:
            from .replay_detect import detect_current_replay
            self.detected.emit(detect_current_replay())
        except Exception:
            self.detected.emit({"running": False, "rofl_path": None,
                                "basis": None, "length": None})


class SimpleWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Montage Studio")
        self.setMinimumSize(720, 560)
        self.setStyleSheet(STYLESHEET)
        self._thread = None
        self._worker = None
        self._build()
        self._refresh_ai()
        self._log_janetto_refs()
        self._detecting_replay = False
        self._replay_timer = QTimer(self)
        self._replay_timer.timeout.connect(self._detect_replay)
        self._replay_timer.start(3000)
        self._detect_replay()

    def _build(self):
        w = QWidget()
        self.setCentralWidget(w)
        v = QVBoxLayout(w)
        v.setContentsMargins(24, 20, 24, 20)
        v.setSpacing(12)
        h = QHBoxLayout()
        title = QLabel("🎬 Montage Studio")
        title.setObjectName("header")
        h.addWidget(title)
        h.addStretch(1)
        self.ai_badge = QLabel("AI: 確認中...")
        self.ai_badge.setObjectName("aiBadge")
        self.ai_badge.setProperty("state", "checking")
        self.ai_badge.setCursor(Qt.PointingHandCursor)
        self.ai_badge.mousePressEvent = lambda e: self._refresh_ai()
        h.addWidget(self.ai_badge)
        v.addLayout(h)
        self.replay_slot = FileSlot(
            "リプレイ",
            "League Replay (*.rofl);;All Files (*)",
            "🎮 再生中のリプレイを自動検出中…（ドロップも可）")
        self.replay_slot.fileChanged.connect(self._update_state)
        v.addWidget(self.replay_slot)
        self.recording_slot = FileSlot(
            "録画",
            "Video (*.mp4 *.mov *.mkv);;All Files (*)",
            "🎬 録画 (.mp4) をドロップ（任意）")
        self.recording_slot.fileChanged.connect(self._update_state)
        v.addWidget(self.recording_slot)
        self.save_slot = DirSlot()
        self.save_slot.fileChanged.connect(self._update_state)
        v.addWidget(self.save_slot)
        # 音楽欄は一番下（保存場所の下）に置く。
        self.music_slot = FileSlot(
            "音楽",
            "Audio (*.mp3 *.wav *.flac *.m4a *.ogg);;All Files (*)",
            "🎵 音楽をドロップ")
        self.music_slot.fileChanged.connect(self._on_music)
        v.addWidget(self.music_slot)
        self.generate_btn = QPushButton("▶ 生成する")
        self.generate_btn.setObjectName("generateButton")
        self.generate_btn.setEnabled(False)
        self.generate_btn.clicked.connect(self._generate)
        v.addWidget(self.generate_btn)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.setVisible(False)
        v.addWidget(self.progress)
        self.phase_label = QLabel("")
        self.phase_label.setObjectName("phaseLabel")
        self.phase_label.setAlignment(Qt.AlignCenter)
        self.phase_label.setVisible(False)
        v.addWidget(self.phase_label)
        opts = QHBoxLayout()
        self.replayonly_check = QCheckBox(
            "replayonly（実プレイを除外）")
        opts.addStretch(1)
        opts.addWidget(self.replayonly_check)
        v.addLayout(opts)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(120)
        self.log.setVisible(False)
        v.addWidget(self.log)

    def _detect_replay(self):
        # 手動で選んだリプレイは上書きしない。生成中も触らない。
        if self.replay_slot.manual or self._detecting_replay:
            return
        if self._thread and self._thread.is_alive():
            return
        self._detecting_replay = True
        worker = ReplayDetectWorker()
        worker.detected.connect(self._on_replay_detected)
        threading.Thread(target=worker.run, daemon=True).start()
        self._replay_worker = worker

    def _on_replay_detected(self, result):
        self._detecting_replay = False
        if self.replay_slot.manual:
            return
        if not result.get("running"):
            return
        rofl = result.get("rofl_path")
        if rofl and rofl != self.replay_slot.path():
            self.replay_slot._set(rofl, manual=False,
                                  note="再生中を自動検出")
            self._update_state()
        elif not rofl and not self.replay_slot.path():
            self.replay_slot.setText(
                "🎮 リプレイ再生中（.rofl が見つかりません。"
                "ドロップしてください）")

    def _refresh_ai(self):
        self.ai_badge.setText("AI: 確認中...")
        self.ai_badge.setProperty("state", "checking")
        self._repolish(self.ai_badge)
        checker = AIStatusWorker()
        checker.status.connect(self._on_ai_status)
        threading.Thread(target=checker.run, daemon=True).start()
        self._checker = checker

    def _log_janetto_refs(self):
        try:
            from .janetto_refs import status as ref_status
            s = ref_status()
            if s["ready"]:
                cats = s["categories"]
                total = sum(cats.values())
                self._initial_log = (
                    f"📚 janetto参照: {total}フレーム "
                    f"({', '.join(f'{k}:{v}' for k, v in cats.items())})")
            else:
                self._initial_log = (
                    "📚 janetto参照: 未構築 "
                    "(janetto_refs/ に動画を置いて "
                    "python -m montage_studio.janetto_refs --build)")
        except Exception:
            self._initial_log = ""

    def _on_ai_status(self, s):
        if not s.get("enabled", True):
            self.ai_badge.setText("AI: 無効化")
            self.ai_badge.setProperty("state", "disabled")
        elif s.get("available"):
            self.ai_badge.setText(
                f"AI: {s.get('checked_model', '?')} ✓")
            self.ai_badge.setProperty("state", "ready")
        else:
            self.ai_badge.setText(
                f"AI: {s.get('checked_model', '?')} 未接続")
            self.ai_badge.setProperty("state", "not_ready")
        self._repolish(self.ai_badge)

    def _repolish(self, w):
        w.style().unpolish(w)
        w.style().polish(w)

    def _on_music(self, path):
        self._update_state()

    def _update_state(self):
        has_music = bool(self.music_slot.path())
        has_video = bool(self.replay_slot.path()
                         or self.recording_slot.path())
        self.generate_btn.setEnabled(has_music and has_video)

    def _generate(self):
        if self._thread and self._thread.is_alive():
            return
        music = self.music_slot.path()
        replay = self.replay_slot.path() or None
        recording = self.recording_slot.path() or None
        save_dir = Path(self.save_slot.path() or Path(music).parent)
        save_dir.mkdir(parents=True, exist_ok=True)
        output_path = save_dir / "montage.mp4"
        n = 2
        while output_path.exists():
            output_path = save_dir / f"montage_{n}.mp4"
            n += 1
        output = str(output_path)
        config = {
            "replayonly_mode":
                self.replayonly_check.isChecked(),
        }
        self.generate_btn.setEnabled(False)
        self.generate_btn.setText("生成中...")
        self.progress.setVisible(True)
        self.phase_label.setVisible(True)
        self.phase_label.setText("🚀 開始準備中...")
        self.log.setVisible(True)
        self.log.clear()
        if getattr(self, "_initial_log", ""):
            self.log.append(self._initial_log)
        self._worker = PipelineWorker(
            replay, recording, music, output, config)
        self._worker.progress.connect(self._on_progress)
        self._worker.phase.connect(self._on_phase)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._thread = threading.Thread(
            target=self._worker.run, daemon=True)
        self._thread.start()

    def _on_progress(self, msg):
        self.log.append(msg)
        sb = self.log.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _on_phase(self, phase):
        self.phase_label.setText(phase)

    def _on_finished(self, result):
        self.progress.setVisible(False)
        self.phase_label.setText("✅ 完了")
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("▶ 生成する")
        ai = result.get("ai_director") or {}
        timings = result.get("timings") or {}
        self.log.append("")
        self.log.append(f"✅ 完了: {result.get('output')}")
        if ai.get("enabled"):
            self.log.append(
                f"🤖 AI: {ai.get('model')} "
                f"({ai.get('applied_fields', 0)} fields)")
        self.log.append(
            f"⏱ 合計 {timings.get('total', '?')}s")
        QMessageBox.information(
            self, "完了",
            f"書き出し完了:\n{result.get('output')}")

    def _on_failed(self, msg):
        self.progress.setVisible(False)
        self.phase_label.setText("❌ 失敗")
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("▶ 生成する")
        self.log.append("")
        self.log.append(f"❌ {msg}")
        QMessageBox.critical(self, "失敗", msg)


def main():
    _ensure_utf8_stdio()
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    w = SimpleWindow()
    w.show()
    sys.exit(app.exec() if hasattr(app, "exec") else app.exec_())


if __name__ == "__main__":
    main()