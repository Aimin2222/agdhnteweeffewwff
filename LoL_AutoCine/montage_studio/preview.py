"""Draft preview ("下書きプレビュー") for Montage Studio. Pure logic, no tkinter.

Two layers (preview-design.md):
(a) timeline + per-shot thumbnails straight from the plan (no rendering),
(b) a draft video: same shots, effects and audio mix as the full
production, drawn at 960x540 / ultrafast / CRF 28 through the existing
render path with draft=True. The draft is a timing/composition check,
not a quality judgement; the full 1080p export remains the final word
on picture quality.

The draft is disposable: it lives in a tempfile directory, has no
manifest, no production history and no create-only rules. It must
never be confused with a production MP4.

This module deliberately does NOT touch project.create() (the
"recording preview", PASS_RECORDING_PREVIEW_ONLY). The new feature is
called "下書きプレビュー" everywhere (code and UI) to avoid that
collision.

Playback is a separate ffplay window (subprocess.Popen, -autoexit,
-window_title). tkinter has no video playback, and embedding would
need frame-by-frame playback with audio drift or a new dependency.
When ffplay is missing, the draft is opened with the OS default
player instead.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import media
from .direction import validate_style
from .live_capture import capture_selection
from .planner import FPS, PlanError
from .production import _plan_check
from .production_render import (ASPECT_HORIZONTAL, ASPECT_VERTICAL,
                                assemble, render_checked)
from .project import OUTPUT_MODES

DRAFT_PREFIX = "autocine-preview-"
DRAFT_NAME = "draft.mp4"
DRAFT_WIDTH = 960
DRAFT_HEIGHT = 540
# Vertical draft (Shorts, design section 4.6): 540x960.
DRAFT_WIDTH_VERTICAL = 540
DRAFT_HEIGHT_VERTICAL = 960
FFPLAY_TITLE = "AutoCine プレビュー（下書き）"


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":"))


def timeline_model(plan, capture_scope="off"):
    """Build the timeline display model from a plan dict (no FFmpeg).

    Returns {"duration_frames", "duration_seconds", "shots": [...],
    "beat_frames", "beat_seconds", "kill_marks": [...], "climax": {...} | None,
    "capture_scope", "capture_summary"}.
    Each shot band carries start/end (frames and seconds), length, kill
    count and the anchor position; each kill mark carries its output
    frame/seconds, role and shot. "climax" carries the drop and climax
    section in output seconds (from plan["climax_analysis"] when
    prepare() ran, else from plan["climax_frame"]), or None when no
    climax was detected. Raises PlanError when the plan shape is invalid.

    capture_scope is the effective filming policy the preview should
    show (combined design step 2): each band also carries
    "capture_planned", "capture_ranges" (output-frame ranges where
    the 3D camera replaces the recording; the whole shot for
    replay-only) and "capture_reason" (why a shot stays recording
    footage under auto/first/all).  The decision comes from
    live_capture.capture_selection(), the same helper production
    uses, so the preview cannot promise filming production would
    not do.  The draft video itself stays recording-based.
    """
    if not isinstance(plan, dict) or plan.get("schema") != "AC_MONTAGE_PLAN_V1":
        raise PlanError("プレビューには有効な計画が必要です")
    if plan.get("fps") != FPS:
        raise PlanError("プレビューには60fpsの計画が必要です")
    shots = plan.get("shots")
    if not isinstance(shots, list) or not 1 <= len(shots) <= 200:
        raise PlanError("プレビューには1〜200ショットの計画が必要です")
    if capture_scope not in ("off", "scan", "first", "all", "auto"):
        raise PlanError("プレビューの撮影範囲が不正です")
    try:
        selection = {row["shot_id"]: row
                     for row in capture_selection(plan, capture_scope)}
    except PlanError:
        # A hand-built plan without a capture handoff still previews;
        # it just cannot promise any filming.
        selection = {}
    replay_only = plan.get("input_mode") == "replay_only"
    bands = []
    marks = []
    for shot in shots:
        try:
            start = shot["output_start"]
            end = shot["output_end"]
            anchor = shot["anchor_output"]
            events = shot["events"]
        except (KeyError, TypeError) as exc:
            raise PlanError("計画のショット形式が不正です") from exc
        if (any(type(v) is not int for v in (start, end, anchor))
                or not 0 <= start < end or not start <= anchor < end
                or not isinstance(events, (list, tuple))):
            raise PlanError("計画のショット形式が不正です")
        shot_events = []
        for event in events:
            try:
                frame = event["output_frame"]
                role = event["role"]
                ident = event["id"]
            except (KeyError, TypeError) as exc:
                raise PlanError("計画のイベント形式が不正です") from exc
            if type(frame) is not int or role not in ("kill", "death", "assist"):
                raise PlanError("計画のイベント形式が不正です")
            shot_events.append({"id": ident, "role": role,
                                "output_frame": frame,
                                "output_seconds": frame / FPS})
            marks.append({"output_frame": frame,
                          "output_seconds": frame / FPS,
                          "role": role, "shot_id": shot["shot_id"],
                          "event_id": ident})
        row = selection.get(shot["shot_id"]) or {}
        planned = bool(row.get("selected") and row.get("filmable"))
        if planned and replay_only:
            ranges = [[start, end]]
        elif planned:
            ranges = [[start + a, start + b]
                      for a, b in row.get("cutaway_ranges") or []]
        else:
            ranges = []
        bands.append({"shot_id": shot["shot_id"],
                      "output_start": start, "output_end": end,
                      "start_seconds": start / FPS,
                      "end_seconds": end / FPS,
                      "length_seconds": (end - start) / FPS,
                      "kill_count": sum(1 for e in shot_events
                                        if e["role"] == "kill"),
                      "event_count": len(shot_events),
                      "anchor_output": anchor,
                      "anchor_seconds": anchor / FPS,
                      "events": shot_events,
                      "capture_planned": planned,
                      "capture_ranges": ranges,
                      "capture_range_seconds": [
                          [a / FPS, b / FPS] for a, b in ranges],
                      "capture_reason": (None if planned
                                         else row.get("reason"))})
    duration = plan.get("duration_frames")
    if type(duration) is not int or duration <= 0:
        raise PlanError("計画の長さが不正です")
    beats = plan.get("beat_frames", [])
    if not isinstance(beats, list) or any(type(b) is not int for b in beats):
        raise PlanError("計画のビート形式が不正です")
    planned_count = sum(1 for b in bands if b["capture_planned"])
    if capture_scope in ("first", "all", "auto"):
        capture_summary = (
            f"3D撮影予定 {planned_count}/{len(bands)}ショット"
            "（緑＝3Dカメラ、灰色＝録画）")
    else:
        capture_summary = "3D撮影なし（録画映像）"
    return {"duration_frames": duration,
            "duration_seconds": duration / FPS,
            "capture_scope": capture_scope,
            "capture_summary": capture_summary,
            "shots": bands,
            "beat_frames": list(beats),
            "beat_seconds": [b / FPS for b in beats],
            "kill_marks": marks,
            "climax": _climax_mark(plan)}


def _climax_mark(plan):
    """Drop/climax marks for the timeline (None when undetected).

    Prefers plan["climax_analysis"] (prepare() output, seconds in the
    selected music section = output seconds); falls back to
    plan["climax_frame"] (make_plan() output, frames) for plans built
    without prepare(). A plan with no climax information yields None.
    """
    analysis = plan.get("climax_analysis")
    if isinstance(analysis, dict) and analysis.get("method") == "ENERGY_RISE_PLATEAU":
        return {"drop_seconds": analysis.get("drop_time"),
                "climax_start_seconds": analysis.get("climax_start"),
                "climax_end_seconds": analysis.get("climax_end"),
                "used_for_finale": bool(analysis.get("used_for_finale"))}
    if isinstance(analysis, dict) and analysis.get("climax_start") is not None:
        return {"drop_seconds": analysis.get("drop_time"),
                "climax_start_seconds": analysis.get("climax_start"),
                "climax_end_seconds": analysis.get("climax_end"),
                "used_for_finale": bool(analysis.get("used_for_finale"))}
    frame = plan.get("climax_frame")
    if type(frame) is int:
        return {"drop_seconds": frame / FPS,
                "climax_start_seconds": None,
                "climax_end_seconds": None,
                "used_for_finale": bool(plan.get("climax_finale", {}).get("used"))}
    return None


def draft_key(plan, styles, assets, output_mode="horizontal"):
    """Hash identifying the exact plan/styles/assets a draft was built from.

    Any change to a shot, a style or an asset hash changes the key, so
    a draft built for an older plan is never mistaken for current.
    The output_mode is part of the key: a vertical draft (540x960) is
    not the same draft as a horizontal one (960x540).
    """
    if not isinstance(plan,dict) or not isinstance(styles,dict) or not styles \
            or not isinstance(assets,dict):
        raise PlanError("下書きの識別情報が不正です")
    value = {"shots": plan.get("shots"), "styles": styles, "assets": assets,
             "output_mode": output_mode}
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def build_draft(project, plan, styles, *, ffmpeg=None, ffprobe=None,
                root=None, output_mode="horizontal", progress=lambda s: None):
    """Render the draft video for a plan. Returns a result dict.

    {"draft_path": str, "qa": dict, "root": str} -- draft_path is
    <root>/draft.mp4 (960x540, 60fps, same audio mix as production),
    qa is the light draft QA (status "DRAFT"), root is the disposable
    temp directory (remove it with discard_draft()).

    Shorts (design section 4.6): output_mode="vertical" renders a
    540x960 vertical draft (the same centre crop as the vertical
    production, at draft size). "both" previews horizontal (there is
    one draft path in PreviewState). An unknown output_mode fails
    loudly.

    Replay-only mode has no recording, so there is no footage to draw
    a draft from before filming: raises PlanError telling the user to
    film first or use the timeline. A failed render removes its partial
    output and re-raises -- a half-drawn draft must never be played.
    """
    if not isinstance(project, dict) or not project \
            or not isinstance(plan, dict) or not plan.get("shots"):
        raise PlanError("下書きプレビューには制作と計画が必要です")
    if not isinstance(styles, dict) or not styles:
        raise PlanError("下書きプレビューには演出計画が必要です")
    if output_mode not in OUTPUT_MODES:
        raise PlanError("出力モードが不正です（horizontal / vertical / both）")
    aspect=ASPECT_VERTICAL if output_mode=="vertical" else ASPECT_HORIZONTAL
    if project.get("input_mode") == "replay_only":
        raise PlanError("リプレイモードの下書き動画には3D撮影が必要です。"
                        "先に撮影するか、タイムラインで確認してください")
    recording = project.get("recording")
    if not recording:
        raise PlanError("下書きプレビューには録画が必要です")
    music = project.get("music")
    if not music:
        raise PlanError("下書きプレビューには楽曲が必要です")
    # Draft preview is libx264 by design: never NVENC-probe.
    ffmpeg, ffprobe = media.tools(ffmpeg, ffprobe, prefer_nvenc=False)
    start = 0.
    analysis = plan.get("music_analysis") or {}
    if isinstance(analysis, dict) and analysis.get("start_seconds") is not None:
        start = media._finite_number(analysis["start_seconds"],
                                     "楽曲の開始位置")
        if start < 0:
            raise PlanError("楽曲の開始位置が不正です")
    shots = _plan_check(plan, recording, music, start, ffprobe)
    ids = [s["shot_id"] for s in shots]
    if not isinstance(styles, dict) or set(styles) != set(ids):
        raise PlanError("演出計画の対応不一致")
    validated = {sid: validate_style(styles[sid]) for sid in ids}
    own_root = root is None
    if own_root:
        root = Path(tempfile.mkdtemp(prefix=DRAFT_PREFIX))
    else:
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
    try:
        # fix26-8: a reused draft root may hold stale segments /
        # candidate / draft from an earlier build; delete the known
        # candidate names so the -n renders below can never adopt
        # them (the draft is disposable by design).
        for stale in list(root.glob("segment-*.mov")) + [
                root / "segments.ffconcat", root / "candidate.mp4",
                root / DRAFT_NAME]:
            media.prepare_candidate(stale)
        names = []
        total_frames = max(1, sum(
            shot["output_end"] - shot["output_start"] for shot in shots))
        done_frames = 0
        last_percent = [-1]
        def emit(percent, label):
            message = media.encode_progress_message(percent, label)
            value = int(message.split("%", 1)[0].rsplit(" ", 1)[1])
            if value > last_percent[0]:
                last_percent[0] = value
                progress(message)
        for i, shot in enumerate(shots):
            frames = shot["output_end"] - shot["output_start"]
            label = f"下書き描画中 {i + 1}/{len(shots)}ショット"
            emit(85 * done_frames / total_frames, label)
            name = f"segment-{i:04d}.mov"
            shot_source = shot.get("source_file") or recording
            has_audio = True
            if shot.get("source_file"):
                try:
                    media.stream(media.probe(
                        media.local_file(shot_source), ffprobe), "audio")
                except Exception:
                    has_audio = False
            render_checked(
                shot_source, shot, root, name, ffmpeg, ffprobe,
                validated[shot["shot_id"]], draft=True, aspect=aspect,
                source_has_audio=has_audio,
                progress_fraction=lambda f, base=done_frames, n=frames,
                    label=label: emit(
                        85 * (base + n * 0.8 * f) / total_frames, label))
            done_frames += frames
            emit(85 * done_frames / total_frames, label)
            names.append(name)
        candidate, qa = assemble(
            root, names, music, plan, start, ffmpeg, ffprobe,
            lambda message: emit(
                96 if "確認中" in message else 85,
                "下書きの最終確認中" if "確認中" in message
                else "下書きの音声を合成中"),
            draft=True, aspect=aspect,
            progress_fraction=lambda f: emit(
                85 + 10 * f, "下書きの音声を合成中"))
        emit(99, "下書きの最終確認中")
        draft = root / DRAFT_NAME
        media.verify_candidate(candidate)
        os.replace(candidate, draft)
        media.verify_candidate(draft)
        return {"draft_path": str(draft), "qa": qa, "root": str(root)}
    except Exception:
        if own_root:
            discard_draft(root)
        raise


def discard_draft(root):
    """Remove a draft temp directory. Only removes directories this
    module created (name starts with DRAFT_PREFIX); anything else is
    left alone so a caller bug can never delete user files."""
    try:
        root = Path(root)
    except (TypeError, ValueError):
        return
    if root.name.startswith(DRAFT_PREFIX) and root.is_dir():
        shutil.rmtree(root, ignore_errors=True)


def shot_thumbnail(source, shot, dst, ffmpeg):
    """Extract one 320px-wide frame for a shot (the kill moment).

    The frame is the anchor frame: source_start +
    (anchor_output - output_start), in frames. Raises PlanError when
    there is no recording (replay-only before filming) or the shot
    shape is invalid. Returns dst (a Path).
    """
    if source is None:
        raise PlanError("サムネイルには録画が必要です")
    source = media.local_file(source)
    try:
        at = shot["source_start"] + (shot["anchor_output"]
                                     - shot["output_start"])
    except (KeyError, TypeError) as exc:
        raise PlanError("サムネイルのショット形式が不正です") from exc
    if type(at) is not int or at < 0:
        raise PlanError("サムネイルの位置が不正です")
    if dst is None or (isinstance(dst, str) and not dst.strip()):
        raise PlanError("サムネイルの保存先が空です")
    if not ffmpeg or (isinstance(ffmpeg, str) and not ffmpeg.strip()):
        raise PlanError("FFmpeg が指定されていません")
    dst = media.prepare_candidate(dst)
    media.call([ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-n",
                "-ss", f"{at / FPS:.9f}", "-protocol_whitelist", "file,pipe",
                "-i", str(source), "-frames:v", "1",
                "-vf", "scale=320:-1", str(dst)], timeout=120)
    media.verify_candidate(dst)
    return dst


def find_ffplay(ffplay=None):
    """Locate ffplay: an explicit path wins, otherwise PATH lookup.
    Returns the path string, or None when ffplay is not available."""
    if ffplay:
        try:
            return str(media.local_file(ffplay))
        except media.MediaError:
            return None
    found = shutil.which("ffplay")
    return str(found) if found else None


def play_draft(path, ffplay, start=0.):
    """Start ffplay in its own window for a draft video. Returns the
    Popen object so the caller can stop it (terminate) and notice when
    the user closes it (poll). Raises MediaError when the draft file
    or the ffplay executable is missing."""
    draft = media.local_file(path, {".mp4"})
    if not ffplay:
        raise media.MediaError("ffplay が見つかりません")
    start = media._finite_number(start, "再生開始位置")
    if start < 0:
        raise media.MediaError("再生開始位置が不正です")
    try:
        return subprocess.Popen(
            [str(ffplay), "-autoexit", "-window_title", FFPLAY_TITLE,
             "-ss", f"{start:.3f}", str(draft)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise media.MediaError(f"ffplay の起動に失敗しました：{exc}") from exc


def open_with_default_player(path):
    """Open a draft with the OS default player (ffplay fallback).

    Windows launches it with os.startfile; elsewhere the path is
    returned so the caller can show it. Always returns the path string.
    """
    draft = media.local_file(path, {".mp4"})
    if os.name == "nt":
        os.startfile(str(draft))  # noqa: S606 -- local file, user action
    return str(draft)


class PreviewState:
    """Draft-preview state machine. Pure logic, no tkinter.

    States: "none" (nothing built yet) -> "building" (draft rendering)
    -> "ready" (playable) -> "stale" (plan changed; rebuild manually).
    A stale draft is never played: mark_stale() clears the draft path
    and returns it so the caller can delete the file.
    """

    def __init__(self):
        self.state = "none"
        self.plan = None
        self.key = None
        self.draft_path = None

    def set_building(self, plan, key):
        self.state = "building"
        self.plan = copy.deepcopy(plan)
        self.key = key
        self.draft_path = None

    def set_ready(self, draft_path):
        if self.state != "building":
            raise PlanError("下書きの作成中ではありません")
        self.state = "ready"
        self.draft_path = str(draft_path)

    def mark_stale(self):
        """Mark the current draft stale. Returns the old draft path
        (or None) so the caller can delete the file; the state no
        longer points at it."""
        old = self.draft_path
        if self.state in ("ready", "building"):
            self.state = "stale"
        self.draft_path = None
        return old

    def is_ready(self):
        return self.state == "ready" and self.draft_path is not None

    def is_stale(self):
        return self.state == "stale"

    def needs_rebuild(self, key):
        return self.state in ("none", "stale") or self.key != key

    def matches_key(self, key):
        return self.key is not None and self.key == key

    def clear(self):
        """Reset to "none". Returns the old draft path (or None) so
        the caller can delete the file."""
        old = self.draft_path
        self.state = "none"
        self.plan = None
        self.key = None
        self.draft_path = None
        return old
