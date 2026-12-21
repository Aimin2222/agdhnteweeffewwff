"""Simplified one-click UI (fix85)."""
from __future__ import annotations

import importlib
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path


def _ensure_utf8_stdio():
    # Windows(cp932)でも ² や絵文字の print で落ちないようにする。
    # pythonw.exe 等では stdout/stderr が None のことがある。
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


_ensure_utf8_stdio()


def _load_qt():
    """PySide6 を優先し、壊れていれば PyQt5 に落とす。

    DLL 不足などは ImportError 以外 (OSError 等) で出ることもあるため
    Exception で受ける。両方駄目なら原因を両方出して止める
    (片方の traceback だけだと実機で原因が分からない)。
    """
    errors = []
    for binding in ("PySide6", "PyQt5"):
        core_loaded = False
        try:
            core = importlib.import_module(f"{binding}.QtCore")
            core_loaded = True
            widgets = importlib.import_module(f"{binding}.QtWidgets")
            signal = getattr(core, "Signal", None) or core.pyqtSignal
            return binding, core, widgets, signal
        except Exception as exc:  # ImportError / OSError(DLL) 等
            errors.append(f"{binding}: {type(exc).__name__}: {exc}")
            if core_loaded:
                # QtCore (Qt 本体 DLL) が載った後に別 binding の
                # Qt5/Qt6 を同プロセスへ重ねると DLL 衝突で
                # 落ちることがある。壊れた binding の原因を
                # そのまま出して止める方が安全。
                break
    raise RuntimeError(
        "Qt (PySide6 / PyQt5) を読み込めませんでした。\n"
        + "\n".join(errors)
        + "\nSTART.bat から起動するか、"
          "python -m pip install PySide6 を実行してください。")


_QT_BINDING, _QtCore, _QtWidgets, Signal = _load_qt()
Qt = _QtCore.Qt
QObject = _QtCore.QObject
QTimer = _QtCore.QTimer
# QLockFile は二重起動防止用。古い PyQt5 等で無ければ無効化して続行する。
QLockFile = getattr(_QtCore, "QLockFile", None)
QApplication = _QtWidgets.QApplication
QMainWindow = _QtWidgets.QMainWindow
QWidget = _QtWidgets.QWidget
QVBoxLayout = _QtWidgets.QVBoxLayout
QHBoxLayout = _QtWidgets.QHBoxLayout
QLabel = _QtWidgets.QLabel
QPushButton = _QtWidgets.QPushButton
QProgressBar = _QtWidgets.QProgressBar
QPlainTextEdit = _QtWidgets.QPlainTextEdit
QMessageBox = _QtWidgets.QMessageBox
QFileDialog = _QtWidgets.QFileDialog
QCheckBox = _QtWidgets.QCheckBox
QComboBox = _QtWidgets.QComboBox


def _import_sibling(name):
    """同パッケージのモジュールを読む。

    `python -m montage_studio.one_click_ui` (START.bat) でも
    `python montage_studio/one_click_ui.py` 直接実行でも動くように、
    相対 import が使えない場合は絶対 import に落とす。
    """
    if __package__:
        return importlib.import_module(f".{name}", __package__)
    try:
        return importlib.import_module(f"montage_studio.{name}")
    except ImportError:
        # montage_studio/ の中から直接実行された場合。
        parent = str(Path(__file__).resolve().parent.parent)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        return importlib.import_module(f"montage_studio.{name}")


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
QLabel#fileDisplay:disabled {
    color: #a0a0a0; background-color: #f0f0f0;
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
QPlainTextEdit {
    background-color: #ffffff; border: 1px solid #c0c0c0;
    border-radius: 4px; color: #000000;
    font-family: "Consolas", monospace; font-size: 10px;
    padding: 6px;
}
QCheckBox { color: #000000; font-size: 11px; }
QCheckBox:disabled { color: #a0a0a0; }
QComboBox {
    background-color: #ffffff; color: #000000;
    border: 1px solid #c0c0c0; border-radius: 6px;
    padding: 10px; font-size: 14px;
}
QComboBox:disabled { color: #a0a0a0; background-color: #f0f0f0; }
"""


# fix139: stage-weighted overall progress.  Weights from
# montage_28 timings (replay12 ai31 filming13 render1 30
# critic5 render2 18 finalize1; normalized to 100).
STAGE_WEIGHTS = (
    ("replay", 12.0), ("ai", 31.0), ("filming", 13.0),
    ("render1", 30.0), ("critic", 5.0), ("render2", 18.0),
    ("finalize", 1.0),
)
STAGE_LABELS = {
    "replay": "リプレイ解析", "ai": "AI演出判断",
    "filming": "撮影", "render1": "レンダリング",
    "critic": "VLM評価", "render2": "再レンダリング",
    "finalize": "仕上げ",
}


def format_minutes(seconds):
    """X.X分 display (Aimin: completion time in minutes)."""
    try:
        return f"{max(0.0, float(seconds)) / 60.0:.1f}分"
    except (TypeError, ValueError):
        return "-分"


class ProgressTracker:
    """Overall % from stage weights + inner stage fraction.

    Pure logic (no Qt) so tests can drive it with log lines.
    Percent never goes backwards; finalize = 100.0%.
    """

    def __init__(self, now=None):
        self._t0 = now
        self.stage = "replay"
        self.inner = 0.0
        self._round = 1
        self.done = False

    def start(self, now):
        self._t0 = now
        self.stage = "replay"
        self.inner = 0.0
        self._round = 1
        self.done = False

    def _set(self, stage, inner):
        order = [k for k, _w in STAGE_WEIGHTS]
        if order.index(stage) < order.index(self.stage):
            return
        if stage == self.stage:
            inner = max(self.inner, inner)
        self.stage = stage
        self.inner = max(0.0, min(1.0, inner))

    def feed(self, msg):
        import re as _re
        text = "" if msg is None else str(msg)
        t = text.strip()
        m = _re.search(r"\[RENDER\] round (\d+)/(\d+)", t)
        if m:
            self._round = int(m.group(1))
            self._set("render1" if self._round == 1
                      else "render2", 0.02)
            return
        m = _re.search(r"shot-(\d+) attempt", t)
        if "[AI-MASTER]" in t or "[AI-PROMPT]" in t:
            if m:
                self._set("ai", 0.15 + 0.8 * min(
                    1.0, int(m.group(1)) / 9.0))
            elif "global" in t:
                self._set("ai", 0.08)
            else:
                self._set("ai", 0.1)
            return
        if t.startswith(("Checking music", "Analyzing music",
                         "Extracting replay", "Selecting music",
                         "Planning shots")) or "[EVENTS]" in t \
                or " kills" in t:
            self._set("replay", 0.5)
            return
        if "[FILM]" in t or "Assigning render" in t \
                or "Solving camera" in t:
            m2 = _re.search(r"shot-(\d+)", t)
            self._set("filming", 0.1 + 0.85 * min(
                1.0, (int(m2.group(1)) if m2 else 1) / 9.0))
            return
        if "[CRITIC]" in t:
            self._set("critic", 0.5)
            return
        m = _re.search(r"^shot (\d+)/(\d+)", t)
        if m:
            frac = int(m.group(1)) / max(1, int(m.group(2)))
            self._set("render1" if self._round == 1
                      else "render2", 0.05 + 0.75 * frac)
            return
        if "xfade" in t or "mixing BGM" in t \
                or "[RENDER" in t:
            self._set("render1" if self._round == 1
                      else "render2", 0.85)
            return
        if t.startswith("Timings:") or "[DIRECTION]" in t:
            self._set("finalize", 0.8)
            return

    def finish(self):
        self.done = True
        self.stage = "finalize"
        self.inner = 1.0

    def percent(self):
        if self.done:
            return 100.0
        total = sum(w for _k, w in STAGE_WEIGHTS)
        acc = 0.0
        for key, weight in STAGE_WEIGHTS:
            if key == self.stage:
                acc += weight * self.inner
                break
            acc += weight
        return round(min(99.9, 100.0 * acc / total), 1)

    def label(self, now=None):
        pct = self.percent()
        elapsed = (max(0.0, now - self._t0)
                   if now is not None and self._t0 is not None
                   else 0.0)
        if self.done:
            return (f"100.0% 完了（{format_minutes(elapsed)}）")
        remain = (elapsed * (100.0 - pct) / pct
                  if pct >= 2.0 and elapsed > 0 else None)
        remain_txt = (format_minutes(remain)
                      if remain is not None else "計算中")
        return (f"{pct:.1f}% {STAGE_LABELS[self.stage]}中 "
                f"経過{format_minutes(elapsed)} "
                f"残り約{remain_txt}")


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
    ("[CRITIC] TIMEOUT", "⚠️ VLM評価タイムアウト（現在の出力で完了）"),
    ("[CRITIC]", "🔍 VLM評価中"),
    ("Timings:", "✅ 完了"),
]


def _local_paths(event):
    """ドロップ内容からローカルパスだけを取り出す。

    ブラウザからの URL / テキストのドロップでは toLocalFile() が
    空文字になる。そのまま採用すると空パスが「選択済み」になる。
    """
    try:
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            return []
        paths = []
        for url in mime.urls():
            try:
                path = url.toLocalFile()
            except Exception:
                continue
            if path:
                paths.append(path)
        return paths
    except Exception:
        return []


def _is_file(path):
    try:
        return bool(path) and Path(path).is_file()
    except (OSError, ValueError):
        return False


def _is_dir(path):
    try:
        return bool(path) and Path(path).is_dir()
    except (OSError, ValueError):
        return False


def _show_message(parent, icon, title, text):
    """パスに < > & が入ってもそのまま表示するメッセージボックス。

    静的メソッドはリッチテキスト自動判定のため、
    "a<b>.mp4" のようなパスが欠けて表示されることがある。
    """
    box = QMessageBox(icon, title, str(text), QMessageBox.Ok, parent)
    box.setTextFormat(Qt.PlainText)
    exec_fn = getattr(box, "exec", None) or box.exec_
    return exec_fn()


def _ask_yes_no(parent, title, text):
    box = QMessageBox(
        QMessageBox.Question, title, str(text),
        QMessageBox.Yes | QMessageBox.No, parent)
    box.setTextFormat(Qt.PlainText)
    box.setDefaultButton(QMessageBox.No)
    exec_fn = getattr(box, "exec", None) or box.exec_
    return exec_fn() == QMessageBox.Yes


_DOR_MARKER_FILES = ("ClipEvents.json", "ReplayOffsets.json",
                     "TotalEvents.json", "matchDetail.json")


def _is_dor_folder(path):
    try:
        p = Path(path)
        return p.is_dir() and any(
            (p / name).is_file() for name in _DOR_MARKER_FILES)
    except (OSError, ValueError):
        return False


class FileSlot(QLabel):
    fileChanged = Signal(str)

    def __init__(self, label, filters, placeholder, allow_dir=False):
        super().__init__(placeholder)
        self._path = ""
        self._filters = filters
        self._placeholder = placeholder
        self._label = label
        self._allow_dir = bool(allow_dir)
        self.manual = False
        self.setObjectName("fileDisplay")
        self.setAlignment(Qt.AlignCenter)
        self.setAcceptDrops(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setMinimumHeight(52)
        # ファイル名に <b> 等が入ってもリッチテキストとして
        # 解釈させない (表示が欠ける)。長い名前は折り返す。
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)

    def mousePressEvent(self, event):
        try:
            if event.button() == Qt.LeftButton and self.isEnabled():
                self._open()
        except Exception:
            traceback.print_exc()

    def dragEnterEvent(self, event):
        if self.isEnabled() and _local_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event):
        # dragEnter だけだと環境によってドロップ可否表示が
        # 途中で外れることがある。
        if self.isEnabled() and _local_paths(event):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event):
        try:
            if not self.isEnabled():
                event.ignore()
                return
            for path in _local_paths(event):
                # 消えたファイルを掴まない。録画欄だけは DOR フォルダー
                # （フォルダー全体を読む）も受け付ける。
                if _is_file(path) or (self._allow_dir and _is_dir(path)):
                    self._set(path)
                    event.acceptProposedAction()
                    return
            event.ignore()
        except Exception:
            traceback.print_exc()
            event.ignore()

    def _open(self):
        start = ""
        if self._path:
            parent = Path(self._path).parent
            if _is_dir(str(parent)):
                start = str(parent)
        path, _ = QFileDialog.getOpenFileName(
            self, f"{self._label}を選択", start, self._filters)
        if path:
            self._set(path)

    def _set(self, path, manual=True, note=""):
        if not path:
            return
        path = str(path)
        if self._allow_dir:
            try:
                p = Path(path)
                if p.is_dir():
                    note = note or "フォルダー全体を読み込み"
                elif _is_dor_folder(p.parent):
                    note = note or "親DORフォルダー全体を読み込み"
            except (OSError, ValueError):
                pass
        self._path = path
        self.manual = manual
        suffix = f"（{note}）" if note else ""
        self.setText(f"{self._label}{suffix}: {Path(path).name}")
        self.setToolTip(path)
        # スタイルシートの [filled="true"] に確実に合わせる
        # (bool のまま渡すとバインディング差で効かないことがある)。
        self.setProperty("filled", "true")
        self.style().unpolish(self)
        self.style().polish(self)
        self.fileChanged.emit(path)

    def path(self):
        return self._path

    def _clear(self):
        """自動検出パスを空に戻す。手動選択の保護は呼び出し側で行う。"""
        self._path = ""
        self.manual = False
        self.setText(self._placeholder)
        self.setToolTip("")
        self.setProperty("filled", "false")
        self.style().unpolish(self)
        self.style().polish(self)
        self.fileChanged.emit("")


class DirSlot(FileSlot):
    """保存場所（フォルダー）選択スロット。"""

    def __init__(self):
        super().__init__(
            "保存場所", "",
            "💾 保存場所を選ぶ（クリック／フォルダーをドロップ）")

    def _open(self):
        start = self._path if _is_dir(self._path) else ""
        if not start:
            try:
                home = str(Path.home())
            except Exception:
                home = ""
            start = home if _is_dir(home) else ""
        path = QFileDialog.getExistingDirectory(
            self, "保存場所を選択", start)
        if path:
            self._set(path)

    def dropEvent(self, event):
        try:
            if not self.isEnabled():
                event.ignore()
                return
            for path in _local_paths(event):
                p = Path(path)
                if _is_dir(path):
                    self._set(path)
                    event.acceptProposedAction()
                    return
                if _is_file(path):
                    # ファイルが落とされたらその親フォルダーを保存先に。
                    self._set(str(p.parent))
                    event.acceptProposedAction()
                    return
            event.ignore()
        except Exception:
            traceback.print_exc()
            event.ignore()

    def _set(self, path, manual=True, note=""):
        if not path:
            return
        path = str(path)
        self._path = path
        self.manual = manual
        self.setText(f"保存場所: {path}")
        self.setToolTip(path)
        self.setProperty("filled", "true")
        self.style().unpolish(self)
        self.style().polish(self)
        self.fileChanged.emit(path)


class RecordingDirSlot(FileSlot):
    """fix91: 録画はフォルダー選択（DORフォルダー全体を読み込む）。"""

    def __init__(self):
        super().__init__(
            "録画フォルダー", "",
            "📁 録画フォルダーをドロップ（またはクリックで選択・任意）",
            allow_dir=True)

    def _open(self):
        start = self._path if _is_dir(self._path) else ""
        if not start and self._path:
            parent = Path(self._path).parent
            start = str(parent) if _is_dir(str(parent)) else ""
        path = QFileDialog.getExistingDirectory(
            self, "録画フォルダーを選択", start)
        if path:
            self._set(path)

    def dropEvent(self, event):
        try:
            if not self.isEnabled():
                event.ignore()
                return
            for path in _local_paths(event):
                if _is_dir(path):
                    self._set(path)
                    event.acceptProposedAction()
                    return
                if _is_file(path):
                    # mp4が落とされたら親フォルダー全体を読む。
                    self._set(str(Path(path).parent))
                    event.acceptProposedAction()
                    return
            event.ignore()
        except Exception:
            traceback.print_exc()
            event.ignore()


class PipelineWorker(QObject):
    progress = Signal(str)
    phase = Signal(str)
    finished = Signal(dict)
    failed = Signal(str)

    def __init__(self, replay, recording, music, output, config,
                 pre_log_lines=None):
        super().__init__()
        self.replay = replay
        self.recording = recording
        self.music = music
        self.output = output
        self.config = config
        # fix108: UI progress/errors also go to montage.log next to
        # the output (start.log only had stdout; the 2026-12-19
        # ReplayFilmError left no trace in any file).
        try:
            self.log_path = str(Path(output).parent / "montage.log")
        except Exception:
            self.log_path = None
        # fix122: REPLAY-DETECT lines buffered in the UI before
        # generation (montage_17 log had zero of them because
        # they only went to the widget, which clear() wipes).
        self.pre_log_lines = list(pre_log_lines or [])

    def _write_log(self, msg):
        if not self.log_path:
            return
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        except OSError:
            pass

    def run(self):
        try:
            one_click_pipeline = _import_sibling(
                "one_click").one_click_pipeline

            def progress_cb(msg):
                # progress(None) 等でも生成自体を落とさない。
                # ウィンドウが閉じられた後の emit 失敗も同様。
                text = "" if msg is None else str(msg)
                self._write_log(text)
                try:
                    self.progress.emit(text)
                except Exception:
                    pass
                stripped = text.strip()
                for prefix, label in PHASE_MAP:
                    if stripped.startswith(prefix):
                        try:
                            self.phase.emit(label)
                        except Exception:
                            pass
                        return

            self._write_log("=== RUN START ===")
            for _line in self.pre_log_lines:
                self._write_log(_line)
            self._write_log(f"replay={self.replay} recording={self.recording} "
                            f"music={self.music} out={self.output}")
            result = one_click_pipeline(
                replay_path=self.replay,
                recording_path=self.recording,
                audio_file=self.music,
                out_mp4=self.output,
                config=self.config,
                progress=progress_cb)
            if not isinstance(result, dict):
                result = {"output": self.output}
            else:
                result = dict(result)
                if not result.get("output"):
                    # 完了表示が「None」にならないよう出力先を補う。
                    result["output"] = self.output
            self._write_log("=== RUN DONE ===")
            self.finished.emit(result)
        except Exception as exc:
            self._write_log("=== RUN ERROR ===")
            self._write_log(f"{type(exc).__name__}: {exc}")
            self._write_log(traceback.format_exc())
            try:
                self.failed.emit(
                    f"{type(exc).__name__}: {exc}\n"
                    f"{traceback.format_exc()}")
            except Exception:
                # ここで落ちると UI が「生成中」のまま固まる。
                traceback.print_exc()


class AIStatusWorker(QObject):
    status = Signal(dict)

    def run(self):
        try:
            ai_director = _import_sibling("ai_director")
            s = ai_director.status()
            if not isinstance(s, dict):
                s = {"available": False}
            else:
                s = dict(s)
            s["enabled"] = bool(
                getattr(ai_director, "AI_DIRECTOR_ENABLED", True))
            s["checked_model"] = str(
                getattr(ai_director, "AI_MODEL", "?"))
            self.status.emit(s)
        except Exception as exc:
            try:
                self.status.emit({
                    "available": False, "enabled": False,
                    "error": f"{type(exc).__name__}: {exc}"})
            except Exception:
                traceback.print_exc()


class ReplayDetectWorker(QObject):
    detected = Signal(dict)

    def run(self):
        result = {"running": False, "rofl_path": None,
                  "basis": None, "length": None}
        try:
            detect = _import_sibling(
                "replay_detect").detect_current_replay
            found = detect()
            if isinstance(found, dict):
                result = found
        except Exception as exc:
            # fix121: import/detect failure is not "not playing".
            result = dict(result, reason=f"worker_error:{type(exc).__name__}")
        try:
            self.detected.emit(result)
        except Exception:
            traceback.print_exc()


class RosterWorker(QObject):
    """fix96: 10人の選手一覧を裏で読む (DOR JSON / 再生中リプレイ)。"""
    loaded = Signal(dict)

    def __init__(self, recording, replay):
        super().__init__()
        self.recording = recording
        self.replay = replay

    def run(self):
        result = {"players": [], "source": None, "default": None}
        try:
            load_roster = _import_sibling(
                "player_select").load_roster
            players, source, default = load_roster(
                self.recording, self.replay)
            result = {"players": players or [],
                      "source": source, "default": default}
        except Exception:
            pass
        try:
            self.loaded.emit(result)
        except Exception:
            traceback.print_exc()


class SimpleWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Montage Studio")
        self.setMinimumSize(720, 560)
        self.setStyleSheet(STYLESHEET)
        self._thread = None
        self._worker = None
        self._checker = None
        self._replay_worker = None
        self._replay_basis = None
        self._detecting_replay = False
        self._ai_checking = False
        self._ai_check_seq = 0
        self._closing = False
        self._close_prompt_open = False
        self._is_generating = False
        self._roster_worker = None
        self._roster_seq = 0
        self._roster_loading = False
        self._initial_log = ""
        # fix122: buffered [REPLAY-DETECT] lines, flushed to
        # montage.log at generation start.
        self._replay_detect_buffer = []
        self._build()
        self._refresh_ai()
        self._log_janetto_refs()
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
        title.setTextFormat(Qt.PlainText)
        h.addWidget(title)
        h.addStretch(1)
        self.ai_badge = QLabel("AI: 確認中...")
        self.ai_badge.setObjectName("aiBadge")
        self.ai_badge.setProperty("state", "checking")
        self.ai_badge.setTextFormat(Qt.PlainText)
        self.ai_badge.setCursor(Qt.PointingHandCursor)
        self.ai_badge.mousePressEvent = self._on_ai_badge_clicked
        h.addWidget(self.ai_badge)
        v.addLayout(h)
        self.replay_slot = FileSlot(
            "リプレイ",
            "League Replay (*.rofl);;All Files (*)",
            "🎮 再生中のリプレイを自動検出中…（.rofl／フォルダードロップも可）",
            allow_dir=True)
        self.replay_slot.fileChanged.connect(self._update_state)
        self.replay_slot.fileChanged.connect(self._refresh_roster)
        v.addWidget(self.replay_slot)
        self.recording_slot = RecordingDirSlot()
        self.recording_slot.fileChanged.connect(self._update_state)
        self.recording_slot.fileChanged.connect(self._refresh_roster)
        v.addWidget(self.recording_slot)
        # fix96: 主人公キャラ指定。生成前に10人から1人を選ぶ。
        player_row = QHBoxLayout()
        player_label = QLabel("👤 主人公キャラ")
        player_label.setTextFormat(Qt.PlainText)
        player_row.addWidget(player_label)
        self.player_combo = QComboBox()
        self.player_combo.addItem(
            "（録画フォルダー／リプレイを選ぶと10人が出ます）", None)
        self.player_combo.setEnabled(False)
        player_row.addWidget(self.player_combo, 1)
        v.addLayout(player_row)
        # fix94: 音楽 -> 保存場所 の順（保存場所が一番下）。
        self.music_slot = FileSlot(
            "音楽",
            "Audio (*.mp3 *.wav *.flac *.m4a *.ogg);;All Files (*)",
            "🎵 音楽をドロップ")
        self.music_slot.fileChanged.connect(self._on_music)
        v.addWidget(self.music_slot)
        self.save_slot = DirSlot()
        self.save_slot.fileChanged.connect(self._update_state)
        v.addWidget(self.save_slot)
        self.generate_btn = QPushButton("▶ 生成する")
        self.generate_btn.setObjectName("generateButton")
        self.generate_btn.setEnabled(False)
        self.generate_btn.clicked.connect(self._generate)
        v.addWidget(self.generate_btn)
        self.progress = QProgressBar()
        # fix139: determinate overall % (was busy spinner)
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setFormat("0.0%")
        self.progress.setVisible(False)
        self._tracker = ProgressTracker()
        self._progress_timer = QTimer(self)
        self._progress_timer.setInterval(1000)
        self._progress_timer.timeout.connect(
            self._refresh_progress)
        v.addWidget(self.progress)
        self.phase_label = QLabel("")
        self.phase_label.setObjectName("phaseLabel")
        self.phase_label.setAlignment(Qt.AlignCenter)
        self.phase_label.setTextFormat(Qt.PlainText)
        self.phase_label.setVisible(False)
        v.addWidget(self.phase_label)
        opts = QHBoxLayout()
        self.replayonly_check = QCheckBox(
            "replayonly（実プレイを除外）")
        opts.addStretch(1)
        opts.addWidget(self.replayonly_check)
        v.addLayout(opts)
        # ログはプレーンテキスト専用の QPlainTextEdit を使う。
        # QTextEdit には appendPlainText が無く生成開始時に落ちる。
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(120)
        self.log.setVisible(False)
        # 進捗が大量に出てもメモリと描画で固まらないよう上限を付ける。
        try:
            self.log.setMaximumBlockCount(2000)
        except Exception:
            pass
        v.addWidget(self.log)

    # --- 状態ヘルパー -------------------------------------------------
    def _generating(self):
        # スレッドの is_alive() で判定しない: finished シグナルを
        # 受けた時点ではワーカースレッドがまだ終了処理中で、
        # 生成ボタンが無効のまま戻らなくなる競合がある。
        return self._is_generating

    def _set_inputs_enabled(self, enabled):
        for widget in (self.replay_slot, self.recording_slot,
                       self.save_slot, self.music_slot,
                       self.replayonly_check):
            widget.setEnabled(enabled)
        self.player_combo.setEnabled(
            bool(enabled) and self.player_combo.count() > 1)

    def _append_log(self, msg):
        # append() は HTML として解釈するので、パスに < > & が
        # 入ると表示が欠ける。プレーンテキストで足す。
        self.log.appendPlainText("" if msg is None else str(msg))
        sb = self.log.verticalScrollBar()
        if sb is not None:
            sb.setValue(sb.maximum())

    # --- リプレイ自動検出 ---------------------------------------------
    def _buffer_replay_detect(self, line):
        # fix122: keep the line for montage.log (flushed at
        # generation start) as well as the on-screen log.
        try:
            buf = getattr(self, "_replay_detect_buffer", None)
            if buf is None:
                buf = self._replay_detect_buffer = []
            if not buf or buf[-1] != line:
                buf.append(line)
            del buf[:-50]
        except Exception:
            pass
        try:
            self._append_log(line)
        except Exception:
            pass

    def _detect_replay(self):
        # 手動で選んだリプレイは上書きしない。生成中も触らない。
        try:
            if (self._closing or self.replay_slot.manual
                    or self._detecting_replay or self._generating()):
                # fix122: record why detection is not running
                # (manual selection was invisible in montage.log).
                _guard = ("closing" if self._closing else
                          "manual_selection"
                          if self.replay_slot.manual else
                          "generating" if self._generating()
                          else "already_detecting")
                if _guard != getattr(
                        self, "_last_replay_guard", None):
                    self._last_replay_guard = _guard
                    self._buffer_replay_detect(
                        f"[REPLAY-DETECT] guard={_guard} "
                        "(auto-detect skipped)")
                return
            self._detecting_replay = True
            worker = ReplayDetectWorker()
            worker.detected.connect(self._on_replay_detected)
            self._replay_worker = worker
            threading.Thread(target=worker.run, daemon=True).start()
        except Exception:
            self._detecting_replay = False
            traceback.print_exc()

    def _on_replay_detected(self, result):
        # スロット内例外は PyQt5 ではアプリごと落ちる。必ず握る。
        self._detecting_replay = False
        try:
            if self._closing or self.replay_slot.manual:
                self._buffer_replay_detect(
                    "[REPLAY-DETECT] guard="
                    + ("closing" if self._closing
                       else "manual_selection")
                    + " (detect result discarded)")
                return
            _reason = (result.get("reason")
                       if isinstance(result, dict) else None)
            _reason_suffix = f" [{_reason}]" if _reason else ""
            if _reason and _reason != getattr(
                    self, "_last_replay_reason", None):
                self._last_replay_reason = _reason
                self._buffer_replay_detect(
                    f"[REPLAY-DETECT] reason={_reason} "
                    f"game_id={result.get('game_id')} "
                    f"candidates={result.get('candidate_count')}")
            if not isinstance(result, dict) or not result.get("running"):
                # 再生が終わったら「再生中」表示だけ元に戻す
                # (自動検出済みパスは生成に使うので残す)。
                # 初期 placeholder の「自動検出中…」のままだと
                # ずっと検出中と誤解されるのでドロップ案内にする。
                if not self.replay_slot.path():
                    self.replay_slot.setText(
                        "🎮 リプレイ (.rofl) をドロップ"
                        "（再生中なら自動検出）")
                return
            rofl = result.get("rofl_path")
            basis = result.get("basis")
            if rofl and _is_file(rofl):
                if basis == "lcu_game_id":
                    note = "再生中を自動検出（gameId一致）"
                elif basis == "latest_rofl":
                    note = "最新候補・要確認（再生中試合と未照合）"
                else:
                    note = "再生中を自動検出"
                if (rofl != self.replay_slot.path()
                        or self._replay_basis != basis):
                    self.replay_slot._set(
                        rofl, manual=False, note=note)
                    self._replay_basis = basis
                    self._update_state()
            elif basis == "game_id_no_match":
                # 再生中だが gameId に一致する .rofl が無い。別試合を
                # 掴まないよう、自動検出で残っている古いパスはクリアする
                # (手動選択は冒頭の manual ガードと下の manual 条件で保護)。
                self._replay_basis = None
                if (self.replay_slot.path()
                        and not self.replay_slot.manual):
                    self.replay_slot._clear()
                    self._update_state()
                if not self.replay_slot.path():
                    self.replay_slot.setText(
                        "🎮 リプレイ再生中だが一致する .rofl が"
                        "見つかりません。ドロップしてください")
            elif not rofl and not self.replay_slot.path():
                self.replay_slot.setText(
                    "🎮 リプレイ再生中（.rofl が見つかりません。"
                    "ドロップしてください）")
        except Exception:
            traceback.print_exc()

    # --- AI 状態 --------------------------------------------------------
    def _on_ai_badge_clicked(self, event):
        try:
            if event.button() == Qt.LeftButton:
                self._refresh_ai()
        except Exception:
            traceback.print_exc()

    def _refresh_ai(self):
        # 連打で確認スレッドを積み上げない。古い結果で
        # 新しい表示を上書きしないよう世代番号を持つ。
        try:
            if self._closing or self._ai_checking:
                return
            self._ai_checking = True
            self._ai_check_seq += 1
            seq = self._ai_check_seq
            self.ai_badge.setText("AI: 確認中...")
            self.ai_badge.setProperty("state", "checking")
            self._repolish(self.ai_badge)
            checker = AIStatusWorker()
            checker._seq = seq
            # lambda 接続は binding/版によってはワーカースレッドで
            # 直接呼ばれ、QWidget 操作が GUI スレッド外になる。
            # QObject の bound メソッドに接続して queued 配送を
            # 保証し、世代番号は sender() 経由で受け取る。
            checker.status.connect(self._on_ai_status_signal)
            self._checker = checker
            threading.Thread(target=checker.run, daemon=True).start()
        except Exception:
            self._ai_checking = False
            traceback.print_exc()

    def _log_janetto_refs(self):
        try:
            ref_status = _import_sibling("janetto_refs").status
            s = ref_status()
            if not isinstance(s, dict):
                s = {}
            if s.get("ready"):
                cats = s.get("categories")
                if not isinstance(cats, dict):
                    cats = {}
                total = 0
                parts = []
                for key, value in cats.items():
                    try:
                        count = int(value)
                    except (TypeError, ValueError):
                        continue
                    total += count
                    parts.append(f"{key}:{count}")
                self._initial_log = (
                    f"📚 janetto参照: {total}フレーム "
                    f"({', '.join(parts)})")
            else:
                self._initial_log = (
                    "📚 janetto参照: 未構築 "
                    "(janetto_refs/ に動画を置いて "
                    "python -m montage_studio.janetto_refs --build)")
        except Exception:
            self._initial_log = ""

    def _on_ai_status_signal(self, s):
        seq = getattr(self.sender(), "_seq", None)
        self._on_ai_status(s, seq)

    def _on_ai_status(self, s, seq=None):
        try:
            if seq is not None and seq != self._ai_check_seq:
                return
            self._ai_checking = False
            if self._closing:
                return
            if not isinstance(s, dict):
                s = {}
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
        except Exception:
            self._ai_checking = False
            traceback.print_exc()

    def _repolish(self, w):
        w.style().unpolish(w)
        w.style().polish(w)

    # --- 主人公キャラ選択 (fix96) ------------------------------------
    def _selected_player(self):
        try:
            data = self.player_combo.currentData()
            return data if isinstance(data, str) and data else None
        except Exception:
            return None

    def _refresh_roster(self, *_args):
        try:
            if self._closing or self._generating():
                return
            recording = self.recording_slot.path() or None
            replay = self.replay_slot.path() or None
            if not recording and not replay:
                return
            self._roster_seq += 1
            worker = RosterWorker(recording, replay)
            worker._seq = self._roster_seq
            worker.loaded.connect(self._on_roster_loaded_signal)
            self._roster_worker = worker
            self._roster_loading = True
            threading.Thread(target=worker.run, daemon=True).start()
        except Exception:
            self._roster_loading = False
            traceback.print_exc()

    def _on_roster_loaded_signal(self, result):
        seq = getattr(self.sender(), "_seq", None)
        self._on_roster_loaded(result, seq)

    def _on_roster_loaded(self, result, seq=None):
        try:
            if seq is not None and seq != self._roster_seq:
                return
            self._roster_loading = False
            if self._closing or not isinstance(result, dict):
                return
            players = result.get("players") or []
            if not players:
                return
            try:
                player_label = _import_sibling(
                    "player_select").player_label
                normalize = _import_sibling(
                    "player_select").normalize_name
            except Exception:
                player_label = lambda p: str(p.get("name", "?"))
                normalize = lambda n: str(n or "").split("#")[0].casefold()
            previous = self._selected_player()
            combo = self.player_combo
            combo.blockSignals(True)
            try:
                combo.clear()
                combo.addItem("全員（指定なし）", None)
                for p in players:
                    if isinstance(p, dict) and p.get("name"):
                        combo.addItem(player_label(p), p["name"])
                # 既定は録画者本人 (DOR basicGameData)。前回選択が
                # あればそれを優先して保持する。
                wanted = previous or result.get("default")
                index = 0
                if wanted:
                    key = normalize(wanted)
                    for i in range(combo.count()):
                        data = combo.itemData(i)
                        if data and normalize(data) == key:
                            index = i
                            break
                combo.setCurrentIndex(index)
            finally:
                combo.blockSignals(False)
            combo.setEnabled(not self._generating())
        except Exception:
            self._roster_loading = False
            traceback.print_exc()

    def _on_music(self, path):
        self._update_state()

    def _update_state(self, *_args):
        try:
            # 生成中にファイル変更で生成ボタンが復活しないようにする。
            if self._generating():
                self.generate_btn.setEnabled(False)
                return
            has_music = bool(self.music_slot.path())
            has_video = bool(self.replay_slot.path()
                             or self.recording_slot.path())
            self.generate_btn.setEnabled(has_music and has_video)
        except Exception:
            traceback.print_exc()

    # --- 生成 -----------------------------------------------------------
    def _generate(self, *_args):
        try:
            self._generate_inner()
        except Exception:
            # ここで落ちると生成ボタン無効のまま固まる/PyQt5では終了。
            # 復旧処理自体が落ちてもスロット外へ出さない。
            traceback.print_exc()
            detail = traceback.format_exc()[-1500:]
            try:
                if not self._generating():
                    self._is_generating = False
                    self._set_inputs_enabled(True)
                    self.generate_btn.setText("▶ 生成する")
                    self.progress.setVisible(False)
                    self._update_state()
            except Exception:
                traceback.print_exc()
            try:
                if not self._closing:
                    _show_message(
                        self, QMessageBox.Critical, "失敗",
                        "生成を開始できませんでした。\n" + detail)
            except Exception:
                traceback.print_exc()

    def _generate_inner(self):
        if self._closing or self._generating():
            return
        music = self.music_slot.path()
        replay = self.replay_slot.path() or None
        recording = self.recording_slot.path() or None
        if not music or not (replay or recording):
            self._update_state()
            return
        # 選択後に移動・削除されたファイルを先に知らせる
        # (パイプライン側の英語エラーより分かりやすく)。
        missing = []
        for _slot_name, p in (("music", music), ("replay", replay),
                              ("recording", recording)):
            if not p:
                continue
            if _is_file(p):
                continue
            # 録画欄のフォルダー（DORフォルダー）はフォルダーのまま有効。
            if _slot_name in ("recording", "replay") and _is_dir(p):
                continue
            missing.append(p)
        if missing:
            _show_message(
                self, QMessageBox.Warning, "ファイルが見つかりません",
                "次のファイルが見つかりません。"
                "選び直してください:\n" + "\n".join(missing))
            return
        # fix105: 録画フォルダーにmp4が無いまま生成して
        # multiangle未生成で終わるのを防ぐ (montage_7: 中身は
        # JSON+cover.pngだけだった)。
        if recording and _is_dir(recording):
            try:
                _vids = [q for q in Path(recording).rglob("*")
                         if q.is_file() and q.suffix.lower() in
                         (".mp4", ".mov", ".mkv", ".webm",
                          ".avi", ".m4v")]
                _names = sorted(
                    q.name for q in Path(recording).iterdir())[:8]
            except OSError:
                _vids, _names = [], []
            if not _vids:
                if not _ask_yes_no(
                        self, "録画フォルダーに動画がありません",
                        f"{recording}\n中身: "
                        f"{', '.join(_names) if _names else '空'}\n\n"
                        "mp4が入っていないため、録画＆リプレイ版"
                        "(multiangle)は作れません。リプレイだけ版"
                        "のみで生成しますか？\n"
                        "（mp4入りのDORフォルダーを選び直す場合は"
                        "「いいえ」）"):
                    return
        save_value = self.save_slot.path()
        if save_value and not _is_dir(save_value):
            _show_message(
                self, QMessageBox.Warning, "保存場所が見つかりません",
                "保存場所のフォルダーが見つかりません。"
                "選び直してください:\n" + save_value)
            return
        try:
            save_dir = (Path(save_value) if save_value
                        else Path(music).parent)
            save_dir.mkdir(parents=True, exist_ok=True)
            if not save_dir.is_dir():
                raise NotADirectoryError(str(save_dir))
            # 相対パス (音楽がファイル名だけ等) でも出力先を固定する。
            save_dir = save_dir.absolute()
        except (OSError, ValueError) as exc:
            _show_message(
                self, QMessageBox.Warning, "保存場所を使えません",
                "保存場所を作成・使用できませんでした:\n"
                f"{save_value or Path(music).parent}\n"
                f"{type(exc).__name__}: {exc}")
            return
        # 2バージョン出力 (_replayonly / _multiangle) のどちらかでも
        # 既存ならベース名を自動連番にして上書きを避ける。
        stem = "montage"
        n = 2
        while any((save_dir / f"{stem}_{ver}.mp4").exists()
                  for ver in ("replayonly", "multiangle")):
            stem = f"montage_{n}"
            n += 1
        output = str(save_dir / f"{stem}.mp4")
        config = {
            "replayonly_mode":
                self.replayonly_check.isChecked(),
            # fix96: 主人公キャラ (None=全員)
            "target_player": self._selected_player(),
            # fix105: AIで作れないときは作らない (ルールfallback禁止)
            "ai_required": True,
        }
        self._set_inputs_enabled(False)
        self.generate_btn.setEnabled(False)
        self.generate_btn.setText("生成中...")
        self.progress.setVisible(True)
        self._tracker.start(time.monotonic())
        self._refresh_progress()
        self._progress_timer.start()
        self.phase_label.setVisible(True)
        self.phase_label.setText("🚀 開始準備中...")
        self.log.setVisible(True)
        self.log.clear()
        if self._initial_log:
            self._append_log(self._initial_log)
        # fix122: hand buffered REPLAY-DETECT lines to the
        # worker so they land in montage.log at RUN START.
        _pre_log = list(getattr(
            self, "_replay_detect_buffer", []) or [])
        self._replay_detect_buffer = []
        self._last_replay_guard = None
        self._worker = PipelineWorker(
            replay, recording, music, output, config,
            pre_log_lines=_pre_log)
        self._worker.progress.connect(self._on_progress)
        self._worker.phase.connect(self._on_phase)
        self._worker.finished.connect(self._on_finished)
        self._worker.failed.connect(self._on_failed)
        self._is_generating = True
        self._thread = threading.Thread(
            target=self._worker.run, daemon=True)
        try:
            self._thread.start()
        except Exception:
            self._is_generating = False
            raise

    def _refresh_progress(self):
        try:
            pct = self._tracker.percent()
            self.progress.setValue(int(pct * 10))
            self.progress.setFormat(f"{pct:.1f}%")
            if self._generating() or self._tracker.done:
                self.phase_label.setText(
                    self._tracker.label(time.monotonic()))
        except Exception:
            traceback.print_exc()

    def _on_progress(self, msg):
        try:
            if not self._closing:
                self._tracker.feed(msg)
                self._refresh_progress()
                self._append_log(msg)
        except Exception:
            traceback.print_exc()

    def _on_phase(self, phase):
        try:
            if not self._closing:
                self.phase_label.setText(
                    "" if phase is None else str(phase))
        except Exception:
            traceback.print_exc()

    def _finish_ui(self, phase_text):
        self._progress_timer.stop()
        if "完了" in str(phase_text):
            self._tracker.finish()
            self._refresh_progress()
            self.progress.setVisible(True)
        else:
            self.progress.setVisible(False)
        self.phase_label.setText(phase_text)
        self._set_inputs_enabled(True)
        self.generate_btn.setText("▶ 生成する")
        self._update_state()

    @staticmethod
    def _critic_unrated(critic):
        if not isinstance(critic, dict):
            return False
        try:
            evaluated = int(critic.get("evaluated", 0) or 0)
        except (TypeError, ValueError, OverflowError):
            evaluated = 0
        return (bool(critic.get("enabled", True))
                and evaluated <= 0
                and str(critic.get("error", "") or "") not in (
                    "", "disabled"))

    def _on_finished(self, result):
        self._is_generating = False
        try:
            if self._closing:
                return
            if not isinstance(result, dict):
                result = {}
            versions = result.get("versions")
            if not isinstance(versions, dict) or not versions:
                versions = {"single": {
                    "version": "single",
                    "output": result.get("output"),
                    "ai_director": result.get("ai_director"),
                    "critic": result.get("critic"),
                    "render_sources": result.get("render_sources"),
                    "kill_mapping": result.get("kill_mapping"),
                }}
            errors = result.get("errors")
            if not isinstance(errors, dict):
                errors = {}
            skipped = result.get("skipped_versions")
            if not isinstance(skipped, dict):
                skipped = {}
            any_unrated = False
            for _vn, _vi in versions.items():
                if not isinstance(_vi, dict):
                    continue
                if _vi.get("critic_unrated") or self._critic_unrated(
                        _vi.get("critic")):
                    any_unrated = True
            if any_unrated:
                phase_text = "完了（VLM critic 未評価）"
            elif errors:
                phase_text = "⚠ 一部のみ完了"
            else:
                phase_text = "✅ 完了"
            self._finish_ui(phase_text)
            timings = result.get("timings")
            if not isinstance(timings, dict):
                timings = {}
            self._append_log("")
            for _sn, _sr in skipped.items():
                self._append_log(
                    f"⚠ 未生成 [{_sn}]: {_sr}")
            for _en, _er in errors.items():
                self._append_log(f"❌ 失敗 [{_en}]: {_er}")
            for vname, vinfo in versions.items():
                if not isinstance(vinfo, dict):
                    continue
                output = vinfo.get("output") or (
                    result.get("output") if vname == "single" else None)
                ai = vinfo.get("ai_director")
                if not isinstance(ai, dict):
                    ai = result.get("ai_director") \
                        if vname == "single" else {}
                if not isinstance(ai, dict):
                    ai = {}
                critic = vinfo.get("critic")
                if not isinstance(critic, dict) and vname == "single":
                    critic = result.get("critic")
                ai_model = (vinfo.get("ai_model") or ai.get("model")
                            or "qwen3-janetto-text-v2:latest")
                critic_model = (
                    vinfo.get("critic_model")
                    or (critic.get("model") if isinstance(critic, dict)
                        else None)
                    or "qwen3-vl-janetto-v3:latest")
                if self._critic_unrated(critic) or vinfo.get(
                        "critic_unrated"):
                    self._append_log(
                        f"⚠ [{vname}] VLM critic 未評価のため要確認: "
                        f"error={(critic or {}).get('error')} "
                        f"reason={(critic or {}).get('reason', '')}")
                self._append_log(f"✅ 完了 [{vname}]: {output}")
                self._append_log(
                    f"🤖 [{vname}] AI: {ai_model} "
                    f"enabled={bool(ai.get('enabled'))} "
                    f"({ai.get('applied_fields', 0)} fields)")
                if isinstance(critic, dict):
                    self._append_log(
                        f"🎬 [{vname}] VLM critic: {critic_model} "
                        f"evaluated={critic.get('evaluated', 0)} "
                        f"boosted={critic.get('changed', 0)} "
                        f"re-render="
                        f"{'yes' if critic.get('rerender') else 'no'}"
                        + (f" error={critic.get('error')}"
                           if critic.get("error") else ""))
                    for sid, ev in (
                            critic.get("evaluations") or {}).items():
                        if not isinstance(ev, dict):
                            continue
                        self._append_log(
                            f"   {sid}: vivid={ev.get('vividness')} "
                            f"color={ev.get('color_harmony')} "
                            f"motion={ev.get('motion_energy')} "
                            f"avg={ev.get('score_average')} "
                            f"{ev.get('decision', '')}")
                sources = vinfo.get("render_sources")
                if not isinstance(sources, dict):
                    sources = result.get("render_sources") \
                        if vname == "single" else None
                if isinstance(sources, dict):
                    self._append_log(
                        f"🎥 [{vname}] sources: mode={sources.get('mode')} "
                        f"recording={sources.get('recording_used')} "
                        f"replay={sources.get('replay_used')} "
                        f"rec_original="
                        f"{sources.get('recording_original_size')}")
                mapping = vinfo.get("kill_mapping")
                if not isinstance(mapping, dict):
                    mapping = result.get("kill_mapping") \
                        if vname == "single" else None
                if isinstance(mapping, dict) and mapping.get("mapped"):
                    self._append_log(
                        f"🎯 [{vname}] kill mapping: "
                        f"mode={mapping.get('mode')} "
                        f"mapped={len(mapping.get('mapped') or [])}")
                    for m in (mapping.get("mapped") or [])[:20]:
                        if not isinstance(m, dict):
                            continue
                        self._append_log(
                            f"   {m.get('shot_id')}: "
                            f"kill@{m.get('kill_time')}s"
                            f" -> {m.get('source_name')} "
                            f"local={m.get('source_anchor')}s "
                            f"(offset={m.get('source_offset')}s)")
                    for warn in (mapping.get("warnings") or [])[:5]:
                        self._append_log(f"   [MAPPING] {warn}")
            self._append_log(
                f"⏱ 合計 {timings.get('total', '?')}s")
            # 閉じる確認ダイアログ表示中 (ネストしたイベントループ)
            # に完了モーダルを重ねない。結果はログに残っている。
            if not self._close_prompt_open:
                out_lines = []
                for vname, vinfo in versions.items():
                    if not isinstance(vinfo, dict):
                        continue
                    out_lines.append(
                        f"[{vname}] {vinfo.get('output')}")
                if skipped:
                    out_lines.append("")
                    out_lines.append("未生成:")
                    for _sn, _sr in skipped.items():
                        out_lines.append(f"  [{_sn}] {_sr}")
                if errors:
                    out_lines.append("")
                    out_lines.append("失敗:")
                    for _en, _er in errors.items():
                        out_lines.append(f"  [{_en}] {_er}")
                if any_unrated:
                    unrated_lines = []
                    for _vn, _vi in versions.items():
                        if not isinstance(_vi, dict):
                            continue
                        _c = _vi.get("critic")
                        if isinstance(_c, dict) and (
                                self._critic_unrated(_c)
                                or _vi.get("critic_unrated")):
                            unrated_lines.append(
                                f"[{_vn}] error={_c.get('error')} "
                                f"{_c.get('reason', '')}")
                    _show_message(
                        self, QMessageBox.Warning,
                        "完了（VLM critic 未評価）",
                        "書き出しは完了しましたが、VLM critic の評価が"
                        "0件の版があります。\n理由: "
                        + " / ".join(unrated_lines)
                        + "\n\n" + "\n".join(out_lines))
                elif errors:
                    _show_message(
                        self, QMessageBox.Warning, "一部のみ完了",
                        "一部の版のみ書き出しました。\n"
                        + "\n".join(out_lines))
                else:
                    _show_message(
                        self, QMessageBox.Information, "完了",
                        "書き出し完了:\n" + "\n".join(out_lines))
        except Exception:
            traceback.print_exc()
            try:
                self._finish_ui("✅ 完了")
            except Exception:
                pass

    def _on_failed(self, msg):
        self._is_generating = False
        try:
            if self._closing:
                return
            text = "" if msg is None else str(msg)
            self._finish_ui("❌ 失敗")
            self._append_log("")
            self._append_log(f"❌ {text}")
            # 全 traceback を出すと画面からはみ出して読めない。
            # 全文はログ欄に残し、ダイアログは末尾だけにする。
            shown = text if len(text) <= 1500 else "…\n" + text[-1500:]
            if not self._close_prompt_open:
                _show_message(self, QMessageBox.Critical, "失敗", shown)
        except Exception:
            traceback.print_exc()
            try:
                self._finish_ui("❌ 失敗")
            except Exception:
                pass

    def closeEvent(self, event):
        try:
            if self._generating() or (
                    self._thread is not None
                    and self._thread.is_alive()):
                # モーダル中も完了/失敗シグナルは配送される。
                # その側でモーダルを重ねないよう印を付ける。
                self._close_prompt_open = True
                try:
                    confirmed = _ask_yes_no(
                        self, "生成中です",
                        "生成中です。閉じると生成は中断され、"
                        "書きかけのファイルが残ることがあります。\n"
                        "閉じますか？")
                finally:
                    self._close_prompt_open = False
                if not confirmed:
                    event.ignore()
                    return
            self._closing = True
            timer = getattr(self, "_replay_timer", None)
            if timer is not None:
                timer.stop()
            event.accept()
        except Exception:
            traceback.print_exc()
            event.accept()


def _acquire_single_instance_lock():
    """二重起動防止。取れなければ None、判定不能なら True を返す。

    2つ同時に生成すると同じ montage.mp4 を取り合うため。
    ロックファイルは一時フォルダーに置く (アプリフォルダーが
    読み取り専用でも起動できるように)。
    """
    if QLockFile is None:
        return True
    try:
        lock = QLockFile(str(
            Path(tempfile.gettempdir())
            / "montage_studio_one_click.lock"))
        if lock.tryLock(100):
            return lock
        return None
    except Exception:
        return True


def main():
    _ensure_utf8_stdio()
    if _QT_BINDING == "PyQt5":
        # PyQt5 は高DPI対応を QApplication 作成前に宣言しないと
        # 高DPI画面でぼやける/小さくなる。PySide6 (Qt6) は既定で有効。
        try:
            QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
            QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        except Exception:
            pass
    try:
        app = QApplication(sys.argv)
    except Exception:
        # platform plugin (qwindows.dll) 不足等。メッセージボックスは
        # 出せないので、理由をコンソール/ログへ残してから上げる。
        print("QApplication を作成できませんでした。"
              "Qt の platform plugin が見つからない可能性があります。",
              file=sys.stderr)
        raise
    try:
        app.setStyle("Fusion")
    except Exception:
        pass
    lock = _acquire_single_instance_lock()
    if lock is None:
        _show_message(
            None, QMessageBox.Information, "Montage Studio",
            "Montage Studio は既に起動しています。")
        return 0
    # ロックはプロセス終了まで保持する (参照を落とすと解放される)。
    app._montage_lock = lock
    try:
        w = SimpleWindow()
    except Exception:
        # ウィンドウが出ないまま消えると原因が分からないので、
        # 理由を表示してから上げる (ログにも traceback が残る)。
        detail = traceback.format_exc()[-1500:]
        try:
            _show_message(
                None, QMessageBox.Critical, "Montage Studio",
                "起動に失敗しました。\n" + detail)
        except Exception:
            pass
        raise
    w.show()
    exec_fn = getattr(app, "exec", None) or app.exec_
    return exec_fn()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        # コンソール (START.bat のログ) に必ず理由を残す。
        traceback.print_exc()
        raise
