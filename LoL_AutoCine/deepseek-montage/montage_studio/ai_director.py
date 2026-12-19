"""AI director: the AI decides ALL presentation (fix99/fix101).

fix99/fix101 design (Aimin): the local AI is the director.  It
interprets the measured music analysis (BPM/beats/downbeats/
energy), decides the music segment, which kills in which order,
the edit plan (per-shot cut length, pre-kill lead-in, which beat
the cut/kill lands on, transitions), the output composition
(fades, BGM/game balance, multiangle source choice) and per
shot the camera, effects, colour, slow/fast ramps and
skillshot emphasis.  The program only measures (music analysis
calculation, filming, HUD hide, tracking), executes the AI
edit/output plan, and clamps every AI value to safe bounds.
Rule-based selection remains ONLY as a fallback when the AI is
disabled/unreachable/returns an unusable plan.
"""
# fix98: AI decides per-shot camera preset / yaw angle / pitch /
# distance / tracking target; program clamps to safe bounds
# (yaw offset +-30deg, pitch 40-60deg, dist mult 0.75-1.35,
# angular rate 2.5deg/s, distance floor 950, HUD always hidden).
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

try:
    from .model_gate import MODEL_LOCK
except ImportError:  # direct script execution / partial vendoring
    import threading
    MODEL_LOCK = threading.RLock()


def _env_int(name, default, lo, hi):
    """Int env var that can never crash import (bad/empty value)
    and is clamped so urlopen never gets a non-positive timeout."""
    try:
        value = int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, value))


AI_DIRECTOR_ENABLED = os.environ.get(
    "MONTAGE_AI_DIRECTOR", "1").strip().lower() not in (
        "0", "false", "no", "off")
AI_MODEL = os.environ.get(
    "MONTAGE_AI_MODEL", "").strip() or "qwen3-janetto-text-v2:latest"
OLLAMA_URL = (os.environ.get(
    "MONTAGE_OLLAMA_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:11434")
# fix104: montage_6実測。45秒ではコールドロード+長大マスター
# プロンプト生成に足りず AI-MASTER/AI director/critic が連鎖
# timeout し、演出が全部ルールfallbackになった (Aimin指摘
# 「ほんとにAIにやらせてるんよね」)。既定150秒。
AI_TIMEOUT = _env_int("MONTAGE_AI_TIMEOUT", 240, 1, 3600)


def _finite(value, default):
    if isinstance(value, bool):
        return default
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: a huge int literal (10**400) in JSON
        # config / AI output must not crash the whole plan.
        return default
    return value if math.isfinite(value) else default


def _is_number(value):
    if not isinstance(value, (int, float)) \
            or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _safe_progress(progress):
    """progress sink that can never break production.

    The default print() can raise UnicodeEncodeError on a
    cp932 console (Japanese log lines) or BrokenPipeError;
    a logging failure must not discard the AI result."""
    if not callable(progress):
        progress = print
    def emit(message):
        try:
            progress(message)
        except Exception:
            pass
    return emit

VALID_TIERS = ("quiet", "medium", "hot")
VALID_LUTS = ("warm", "greencut", "sun")
VALID_TRANSITIONS = ("fade", "fadeblack", "wipeleft",
                     "wiperight", "slideleft", "slideright")
VALID_CAMERA_STYLES = ("orbit", "push_in", "pull_out", "crane")
VALID_VIGNETTES = ("PI/6", "PI/5", "PI/4", "PI/3")
VALID_SS_COLORS = ("gold", "violet", "cyan", "orange", "red")
VALID_TRACK_TARGETS = ("protagonist", "victim", "midpoint")
# fix101: AI edit/output plan vocabulary (program clamps+executes)
VALID_CUT_ON = ("downbeat", "beat", "energy_peak", "free")
VALID_KILL_ON = ("downbeat", "beat", "free")
VALID_SOURCES = ("recording", "replay", "auto")
VALID_KILL_EFFECTS = ("flash", "ca_pulse", "bloom_burst",
                      "zoom_punch", "none")
VALID_BEAT_EFFECTS = ("none", "camera_pulse", "effect_pulse",
                      "both")
VALID_CAMERA_MODES = ("preset", "preset_sequence", "free")
VALID_MOTION_BLUR = ("none", "low", "medium", "strong")
VALID_SFX_DUCKING = ("none", "low", "medium", "strong")
VALID_EASINGS = ("linear", "ease_in", "ease_out", "ease_in_out",
                 "smoothstep")

_STYLE_TO_PRESET = {
    "orbit": "orbit_right",
    "push_in": "push_in",
    "pull_out": "pull_back",
    "crane": "high_crane",
}

JANETTO_STYLE_DOC = """\
# 参考スタイル: じゃねっとさん実測（836投稿列挙・830本目視・直近18本モーション測定）
# + lolnam撮影方式。ローカルAIはこの基準で判断すること。
- 核: 派手なエフェクト盛りではなく、引いたワイドで位置関係を読ませ、
  スキル/キルの山場だけ緩やかに寄るか色を転ばせ、すぐ引いて結果を見せる。
- 占有率（画面高比）: ワイド4〜8%（全体の5〜7割）/ 追走ミディアム8〜15% /
  スキル・キル寄り15〜25%（通常ピーク10〜22%）/ ヒーロー25〜50%は原則1本1回。
  占有率だけ真似て寄り過ぎない。主人公だけのアップ禁止、2人と戦闘が読める画。
- 俯角: ワイド50〜65° / ミディアム40〜55° / 寄り25〜40°。寄る=俯角を下げる、
  引く=上げる。基準は56°前後、山場で20°級まで。FOV40固定（lolnam）、
  寄り引きはズームでなくカメラ位置移動。
- カット: 1戦闘ワンカット志向。カットは場所・局面が変わる時だけ
  （16〜55秒でハードカット0〜2回）。画角変化はカメラ移動で作る。
  音ハメのカット/キルはビート・ダウンビートに置くが、戦闘を細切れにしない。
- 動き: 常時緩く動く。回り込み中央値2.1°/秒、通常上限2.5°/秒・一方向、
  逆回転なし。山場の寄りは+20〜35%/秒を1〜2.5秒（8%→18%を2秒級）。
  引きは-20〜-47%/秒。寄った後は引いて結果を見せる。寄りっぱなし禁止。
- 山場: 寄りゼロ+放射ブラー/発光1発も主流。強調順は 寄り > スキルVFX発光 >
  周辺ブラー(DoF/霧) > 白フラッシュ。全面色転びは1ショット1支配色相。
- 色: 茶褐色の地面を低彩度に沈め、川/空のティールとスキル光
  （紫/ピンク/水色/金/橙）だけ高彩度に残す。Warm(Fog)系。
  黒を持ち上げ、白霧で奥行き。紫一色に染めるのは色転びの山場だけ。
- 終わり: 決め画保持2〜4秒 / 引きの余韻 / 霧・ブラーフェード0.5〜1.5秒。
  ブツ切りしない。フィナーレはスロー+俯瞰+暖色。
- 表示: HUDなし、HPバーのみが現在形。キル文字なし。
- スピードランプ: 移動1.20〜1.35x → キル0.55〜0.65x → 余韻1.0x
  （0.50未満の極端なスローは使わない）
- 構成の型（実測）: 俯瞰導入→スキル/R発動で急接近→
  ローアングル+スロー→俯瞰復帰→ドロップで急ズーム→
  シェイク/回転ブラー近接→終盤ズーム引き+フラッシュ。
  viewpoint_sequenceとbeat_effectでこの流れを組む。
  音ハメはイベント×ビート、山場だけ強く、連打しない
  （クールダウン）。弱拍は弱く、強拍/ドロップは派手に。
- 開始の型: 俯瞰遠距離ワンカット→緩やかに寄る→スキル発動で
  急push-in+ブラー→強拍カットでローアングル近接+強いスロー→
  着弾で俯瞰へ急復帰+フラッシュ。camera_mode=preset（viewpoint_sequenceで視点切替）
  のcamera_segments（beat_start/beat_end/preset/easing）で
  拍範囲ごとに視点を切り替える。数値は固定せず実音楽の
  ダウンビートに合わせAIが決める。
- 却下済み: キル文字/SKILLSHOT文字、フィルムグレイン、between()点滅、
  定数CA、過剰なshake、mpdecimate、チーズSFX、スマートカット、暗いビネット
"""


def _cache_dir():
    try:
        base = Path.home()
    except (RuntimeError, OSError):
        # Path.home() raises when HOME/USERPROFILE cannot be
        # determined (service account, stripped environment);
        # fall back to the temp folder instead of failing AI.
        base = Path(tempfile.gettempdir())
    p = base / ".cache" / "montage_studio" / "ai_director"
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # cache is best-effort; reads/writes handle failure
    return p


CACHE_VERSION = 9  # fix111: viewpoint_sequence + kill_effect required


def _cache_key(shot_plan):
    if isinstance(shot_plan, dict):
        # Exclude our own previous result: including it made
        # every re-run miss the cache it had just written.
        shot_plan = {k: v for k, v in shot_plan.items()
                     if k != "ai_director"}
    try:
        payload = json.dumps(
            {"cache_version": CACHE_VERSION, "model": AI_MODEL,
             "plan": shot_plan},
            sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # Circular refs / exotic keys: cache simply misses.
        payload = repr((CACHE_VERSION, AI_MODEL, type(shot_plan)))
    return hashlib.sha256(
        payload.encode("utf-8", "replace")).hexdigest()[:16]


VALID_TARGET_FOCUS_FALLBACKS = ("killer_only", "victim_only", "raise")


def _valid_preset_names():
    try:
        from .camera_presets import CAMERA_PRESETS
        return set(CAMERA_PRESETS.keys())
    except Exception:
        return set()


def missing_required_ai_fields(result, n_shots=None):
    """fix109: AI-required per-shot fields gate.

    Returns a list of "shot-i:field" strings for every required
    AI decision that is absent/invalid.  Empty list = usable.
    The program never fills these with defaults: a cached plan
    from an older prompt schema, or a fresh AI answer that drops
    a field, must be re-asked, not silently completed.
    """
    missing = []
    shots = result.get("shots") if isinstance(result, dict) else None
    if not isinstance(shots, list) or not shots:
        return ["shots"]
    if n_shots is not None and len(shots) < n_shots:
        missing.append(f"shots[{len(shots)}<{n_shots}]")
    valid_presets = _valid_preset_names()
    # fix110: every creative decision is the AI's.  A field the AI
    # did not return must trigger a correction retry / abort, never
    # a program-side default (shake/bloom/flash/saturation/...).
    _enum_required = {
        "tier": VALID_TIERS, "lut": VALID_LUTS,
        "camera_track_target": VALID_TRACK_TARGETS,
        "transition_in": VALID_TRANSITIONS,
        "skillshot_color": VALID_SS_COLORS,
        "kill_effect": VALID_KILL_EFFECTS,
        "beat_effect": VALID_BEAT_EFFECTS,
        "camera_mode": VALID_CAMERA_MODES,
        "motion_blur": VALID_MOTION_BLUR,
    }
    _num_required = (
        "camera_distance_mult", "camera_yaw_offset_deg",
        "camera_pitch_deg", "punch_strength", "speed_ramp_slow",
        "speed_ramp_fast", "skillshot_emphasis", "saturation",
        "contrast", "bloom_opacity", "shake", "flash_brightness",
        "cinema_bar_fraction")
    _presets_seq = []
    _colors_seq = []
    _effects_seq = []
    for i, ai in enumerate(shots):
        if not isinstance(ai, dict):
            missing.append(f"shot-{i + 1:03d}:not_dict")
            continue
        tf = ai.get("target_focus")
        if not (isinstance(tf, dict)
                and _is_number(tf.get("killer"))
                and _is_number(tf.get("victim"))
                and max(0.0, float(tf["killer"]))
                + max(0.0, float(tf["victim"])) > 0):
            missing.append(f"shot-{i + 1:03d}:target_focus")
        if ai.get("target_focus_fallback") not in \
                VALID_TARGET_FOCUS_FALLBACKS:
            missing.append(
                f"shot-{i + 1:03d}:target_focus_fallback")
        preset = ai.get("camera_preset")
        if valid_presets and preset not in valid_presets:
            # camera_style is an older AI vocabulary that maps to a
            # preset; accept it only when the AI actually chose it.
            if ai.get("camera_style") not in VALID_CAMERA_STYLES:
                missing.append(f"shot-{i + 1:03d}:camera_preset")
                preset = None
        _presets_seq.append(preset)
        _colors_seq.append(ai.get("skillshot_color"))
        _effects_seq.append(ai.get("kill_effect"))
        # fix111: viewpoint_sequence = AI-chosen 1-3 presets shown
        # in order inside one shot (multi-viewpoint, Aimin request).
        if ai.get("camera_mode") == "preset_sequence":
            _seg = ai.get("camera_segments")
            _ok = isinstance(_seg, list) and 1 <= len(_seg) <= 4
            if _ok:
                _prev_end = None
                for _s in _seg:
                    if not (isinstance(_s, dict)
                            and _is_number(_s.get("beat_start"))
                            and _is_number(_s.get("beat_end"))
                            and _s["beat_end"] > _s["beat_start"]
                            and _s.get("preset") in
                            (valid_presets or {_s.get("preset")})
                            and _s.get("easing") in VALID_EASINGS
                            and (_prev_end is None
                                 or _s["beat_start"] >= _prev_end)):
                        _ok = False
                        break
                    _prev_end = _s["beat_end"]
            if not _ok:
                missing.append(
                    f"shot-{i + 1:03d}:camera_segments")
        if ai.get("camera_mode") == "free":
            _kf = ai.get("camera_keyframes")
            if not (isinstance(_kf, list) and 2 <= len(_kf) <= 8
                    and all(isinstance(k, dict)
                            and _is_number(k.get("beat_offset"))
                            and _is_number(k.get("yaw"))
                            and _is_number(k.get("pitch"))
                            and _is_number(k.get("dist"))
                            and k.get("easing") in VALID_EASINGS
                            for k in _kf)):
                missing.append(
                    f"shot-{i + 1:03d}:camera_keyframes")
        _vp = ai.get("viewpoint_sequence")
        if not (isinstance(_vp, list) and 1 <= len(_vp) <= 3
                and all(isinstance(v, str)
                        and (not valid_presets or v in valid_presets)
                        for v in _vp)):
            missing.append(f"shot-{i + 1:03d}:viewpoint_sequence")
        for _f, _valid in _enum_required.items():
            if ai.get(_f) not in _valid:
                missing.append(f"shot-{i + 1:03d}:{_f}")
        for _f in _num_required:
            if not _is_number(ai.get(_f)):
                missing.append(f"shot-{i + 1:03d}:{_f}")
    # fix110: camera diversity is an AI decision, but three or more
    # identical presets in a row is the measured failure shape
    # (orbit_right x4, montage_8) -> correction retry, not a
    # program-side preset substitution.
    for i in range(2, len(_presets_seq)):
        if _presets_seq[i] and _presets_seq[i] == _presets_seq[i-1] \
                == _presets_seq[i-2]:
            missing.append(
                f"shot-{i + 1:03d}:camera_preset_repeat3")
    # fix111: kill effect / colour must vary (montage_9: cyan x5).
    # fix111 measured: all-same diversity as hard gate aborted
    # production (AI repeated cyan after correction). Diversity
    # stays prompt-guided; missing/invalid fields still gate.
    return missing


def missing_master_fields(result, n_shots):
    """fix110: master-only AI decisions gate (music interpretation,
    per-shot edit plan, output plan).  Missing pieces used to fall
    back to program rule values; now they are correction-retried /
    abort like every other creative field."""
    missing = []
    if not isinstance(result, dict):
        return ["master_result"]
    interp = result.get("music_interpretation")
    if not isinstance(interp, dict):
        missing.append("music_interpretation")
    else:
        for f in ("climax_time", "drop_time"):
            if not _is_number(interp.get(f)):
                missing.append(f"music_interpretation.{f}")
    edit = result.get("edit_plan")
    if not isinstance(edit, list) or len(edit) < n_shots:
        missing.append("edit_plan")
    else:
        for i, row in enumerate(edit[:n_shots]):
            if not isinstance(row, dict):
                missing.append(f"edit_plan[{i}]")
                continue
            for f in ("shot_duration_seconds", "pre_kill_seconds",
                      "transition_seconds"):
                if not _is_number(row.get(f)):
                    missing.append(f"edit_plan[{i}].{f}")
            if row.get("cut_on") not in VALID_CUT_ON:
                missing.append(f"edit_plan[{i}].cut_on")
            if row.get("kill_on") not in VALID_KILL_ON:
                missing.append(f"edit_plan[{i}].kill_on")
            if row.get("transition_in") not in VALID_TRANSITIONS:
                missing.append(f"edit_plan[{i}].transition_in")
            if row.get("source") not in VALID_SOURCES:
                missing.append(f"edit_plan[{i}].source")
    out = result.get("output_plan")
    if not isinstance(out, dict):
        missing.append("output_plan")
    else:
        if out.get("sfx_ducking") not in VALID_SFX_DUCKING:
            missing.append("output_plan.sfx_ducking")
        for f in ("fade_in_seconds", "fade_out_seconds",
                  "bgm_volume", "game_volume", "beat_pulse"):
            if not _is_number(out.get(f)):
                missing.append(f"output_plan.{f}")
    return missing


def _correction_prompt(prompt, missing):
    return prompt + (
        "\n\n# Correction (required fields missing)\n"
        "The previous answer was missing/invalid required "
        "per-shot AI decisions: " + ", ".join(missing[:20]) + ". "
        "Return the full JSON again with EVERY shot containing "
        "ALL required per-shot fields from the output format "
        "(tier, lut, camera_preset, camera_distance_mult, "
        "camera_yaw_offset_deg, camera_pitch_deg, "
        "camera_track_target, target_focus, "
        "target_focus_fallback, punch_strength, transition_in, "
        "speed_ramp_slow, speed_ramp_fast, skillshot_color, "
        "skillshot_emphasis, saturation, contrast, "
        "bloom_opacity, shake, flash_brightness, "
        "cinema_bar_fraction, viewpoint_sequence (1-3 preset "
        "names), kill_effect, beat_effect), plus "
        "music_interpretation, "
        "edit_plan and output_plan when the format asks for them. "
        "Never use the same camera_preset three shots in a row. "
        "Do not omit any shot.")


def _cache_get(key):
    p = _cache_dir() / f"{key}.json"
    try:
        if p.is_file():
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def _cache_set(key, data):
    # Best-effort: a failed cache write (read-only home, full
    # disk, Japanese path issue) must not discard a good AI
    # result that was already obtained.
    try:
        p = _cache_dir() / f"{key}.json"
        p.write_text(
            json.dumps(data, ensure_ascii=False, indent=2),
            encoding="utf-8")
    except Exception:
        pass


def _summarize_energy(curve, buckets=10):
    try:
        buckets = max(1, int(buckets))
    except (TypeError, ValueError):
        buckets = 10
    if not isinstance(curve, (list, tuple)) or not curve:
        return [0.5] * buckets
    if len(curve) > 10000:
        # A corrupt/huge curve must not stall prompt building.
        stride = len(curve) / 10000.0
        curve = [curve[int(i * stride)] for i in range(10000)]
    values = [_finite(v, 0.5) for v in curve]
    step = max(1, len(values) // buckets)
    out = []
    for i in range(buckets):
        seg = values[i * step:(i + 1) * step]
        out.append(round(sum(seg) / max(1, len(seg)), 2)
                   if seg else 0.5)
    return out


def _shot_name(shot, field):
    for ev in shot.get("events") or []:
        if isinstance(ev, dict) and ev.get(field):
            return str(ev[field])[:48]
    return "?"


def _build_prompt(shot_plan):
    if not isinstance(shot_plan, dict):
        shot_plan = {}
    music = shot_plan.get("music")
    if not isinstance(music, dict):
        music = {}
    shots = shot_plan.get("shots")
    if not isinstance(shots, list):
        shots = []
    energy_summary = _summarize_energy(
        music.get("energy_curve") or [])
    mux_dur = max(0.0, _finite(music.get("duration"), 30.0))
    climax_t = _finite(music.get("climax_t"), 0.0)
    mux_rel = climax_t / max(mux_dur, 1e-6)
    try:
        from .camera_presets import (
            preset_menu_text, get_preset_names)
        preset_options = preset_menu_text()
        preset_names = "|".join(get_preset_names())
    except ImportError:
        preset_options = "  - orbit_right"
        preset_names = "orbit_right"
    try:
        from . import janetto_refs as _jr
        _ref_status = _jr.status()
    except Exception:
        _ref_status = {"ready": False, "categories": {}}
    _ref_line = (
        "# 参照フレーム: janetto/lolnam参照ライブラリ構築済み "
        f"{_ref_status.get('categories')}。完成後はVLM criticが"
        "参照フレームと比較して評価するので、上の実測基準に"
        "沿って演出すること"
        if _ref_status.get("ready") else
        "# 参照フレーム: 未構築。上のじゃねっと実測基準で判断すること")
    lines = [
        JANETTO_STYLE_DOC, _ref_line, "",
        "あなたはLeague of Legendsモンタージュの演出家です。",
        "以下のショット計画に対し、各ショットの演出をJSONで返してください。",
        "",
        "# 音楽",
        f"- BPM: {_finite(music.get('bpm'), 120.0):.0f}",
        f"- クライマックス時刻: {climax_t:.1f}秒"
        f" (全{mux_dur:.1f}秒の{mux_rel:.0%})",
        f"- エネルギー曲線(10区間): {energy_summary}",
        "",
        "# ショット一覧",
    ]
    raw_curve = music.get("energy_curve") or []
    sorted_anchors = sorted(
        _finite(s.get("anchor_time"), 0.0) for s in shots
        if isinstance(s, dict))
    for s in shots[:500]:
        if not isinstance(s, dict):
            continue
        anchor = _finite(s.get("anchor_time"), 0.0)
        prev_anchors = [a for a in sorted_anchors if a < anchor - 1e-6]
        gap = (anchor - prev_anchors[-1]) if prev_anchors else 0.0
        out_start = _finite(s.get("output_start"), 0.0)
        out_end = _finite(s.get("output_end"), out_start)
        if isinstance(raw_curve, (list, tuple)) and raw_curve and mux_dur > 0:
            n = len(raw_curve)
            i0 = max(0, min(n - 1, int(out_start / mux_dur * n)))
            i1 = max(i0 + 1, min(n, int(out_end / mux_dur * n) + 1))
            seg = [_finite(v, 0.5) for v in raw_curve[i0:i1]]
            shot_energy = round(sum(seg) / max(1, len(seg)), 2)
        else:
            shot_energy = 0.5
        lines.append(
            f"- {str(s.get('shot_id', '?'))[:64]}: "
            f"kill@{anchor:.2f}s, "
            f"gap_from_prev_kill={gap:.2f}s, "
            f"music_energy={shot_energy:.2f}, "
            f"skillshot={bool(s.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(s.get('multi_kill_count'), 1))))}, "
            f"finale={bool(s.get('is_finale'))}, "
            f"duration={out_end - out_start:.1f}s, "
            f"killer={_shot_name(s, 'killer')}, "
            f"victim={_shot_name(s, 'victim')}")
    lines += [
        "",
        "# カメラプリセット",
        preset_options,
        "",
        "# 出力形式（JSONのみ、説明文不要）",
        "{",
        '  "mood": "energetic|cinematic|dramatic",',
        '  "shots": [',
        '    {',
        '      "shot_id": "shot-001",',
        '      "tier": "quiet|medium|hot",',
        '      "lut": "warm|greencut|sun",',
        f'      "camera_preset": "{preset_names}",',
        '      "camera_distance_mult": 1.25,',
        '      "camera_yaw_offset_deg": 0,',
        '      "camera_pitch_deg": 42,',
        '      "camera_track_target": "protagonist|victim|midpoint",',
        '      "target_focus": {"killer": 0.7, "victim": 0.3},',
        '      "target_focus_fallback": "killer_only|victim_only|raise",',
        '      "punch_strength": 0.10,',
        '      "transition_in": "fade|fadeblack|wipeleft",',
        '      "speed_ramp_slow": 0.60,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "bloom_opacity": 0.16,',
        '      "shake": 0.8,',
        '      "flash_brightness": 0.15,',
        '      "saturation": 1.08,',
        '      "contrast": 1.08,',
        '      "speed_ramp_fast": 1.08,',
        '      "skillshot_emphasis": 0.7,',
        '      "cinema_bar_fraction": 0.06,',
        '      "viewpoint_sequence": ["wide_establish", "push_in"],',
        '      "kill_effect": "flash|ca_pulse|bloom_burst|zoom_punch|none",',
        '      "beat_effect": "none|camera_pulse|effect_pulse|both",',
        '      "camera_mode": "preset|free",',
        '      "camera_keyframes": [{"beat_offset": 0, "yaw": 0, "pitch": 48, "dist": 2100, "easing": "smoothstep"}],',
        '      "camera_segments": [{"beat_start": 0, "beat_end": 8, "preset": "wide_establish", "easing": "smoothstep"}],',
        '      "motion_blur": "none|low|medium|strong",',
        '      "reason": "日本語で理由"',
        '    }',
        '  ]',
        "}",
        "",
        "# 判断基準",
        "- opening は medium を基本（静かな場面でも quiet 固定にしない）、"
        "finale=hot必須",
        "- 全ショットを quiet にしない。音楽エネルギーが高い/キル間隔が短い/"
        "マルチキルは hot または medium、quiet は本当に静かな遷移だけに使う",
        "- skillshotはlut=sun、punch強め(0.14-0.20)、"
        "camera_preset=close_quarter または push_in、"
        "bloom_opacity=0.24-0.34でスキル/スキンVFXの色と光を強める",
        "- multi_kill(>=2)はcamera_preset=orbit_left または orbit_right、"
        "文字は絶対に生成しない",
        "- finaleはcamera_preset=high_crane または pull_back",
        "- 静かな区間はspeed_ramp_slow=0.65-0.80、"
        "camera_preset=wide_establish または orbit_right",
        "- クライマックス付近はspeed_ramp_slow=0.55-0.65",
        "- transition_in: finale前はfadeblack、通常はfade",
        "- punch_strengthは0.06-0.22の範囲",
        "- camera_distance_mult: 0.85=寄り、1.0=標準、1.25=引き、"
        "1.35=ワイド。基本は広く見せて（1.15-1.35）決めどころだけ"
        "寄る。ずっと近い画にしない"
        "（カメラ速度2.5度/秒以下・距離フロア950はルール側で必ず守る）",
        "- 撮影カメラはあなたがショットごとに決める: camera_preset、"
        "camera_yaw_offset_deg（被写体まわりの角度 -30〜30、"
        "正面寄り=0、斜め=±20前後）、camera_pitch_deg（俯角40〜60。"
        "通常40-45、ワイド/フィナーレだけ50-55。全ショット俯瞰に"
        "しない）、camera_distance_mult、"
        "camera_track_target（追従対象: protagonist=主人公寄り、"
        "victim=被害者寄り、midpoint=2人の中点。どの場合も主人公と"
        "被害者の2人が画に入る構図をプログラムが保証する）",
        "- 追従対象の目安: 通常キル=midpoint、スキルショットで"
        "主人公の動きが主役=protagonist、被害者の倒れる瞬間を"
        "見せたい=victim、マルチキル=midpoint。主人公だけの"
        "アップにはしない（戦闘全体が見える2人構図が基本）",
        "- target_focus: キル地点の焦点を主人公と被害者のどちらに"
        "寄せるかをあなたが決める（killer+victim=1.0）。通常は"
        "killer 0.6-0.8、被害者の倒れる瞬間が主役ならvictimを上げる",
        "- target_focus_fallback: 軌道が片方しか取れない場合の代替を"
        "あなたが決める（killer_only/victim_only/raise）。"
        "target_focusとtarget_focus_fallbackは必須。欠けると撮影停止",
        "- HUDはプログラム側で必ず消すので考慮不要。安全範囲外の"
        "カメラ値はプログラム側でクランプされる",
        "- bloom_opacity: 0.05-0.22（スキル/スキンVFXが光るショットは0.16前後。"
        "盛りすぎると画面が紫/白に転ぶ）",
        "- shake: 0.0-1.5（キル時の滑らかな減衰振動。過剰にしない）",
        "- flash_brightness: 0.05-0.20（白飛び禁止）",
        "- saturation: 0.95-1.15、contrast: 0.98-1.12。"
        "色味はあなたが決める。紫一色に染めない（山場の1色転びだけ）",
        "- speed_ramp_fast: 1.00-1.12（早送りにしない）",
        "- skillshot_color: 物理=gold/orange、魔法=violet/cyan、炎=red",
        "- 文字(text)、色収差(rgbashift)、ビネット(vignette)、"
        "フィルムグレイン(grain)は禁止。出力JSONに含めない",
        "- 全フィールド必須。1つでも欠けると訂正再質問の後、"
        "撮影停止になる。プログラム側のデフォルト演出は存在しない",
        "- camera_presetを3ショット連続で同じにしない。局面ごとに"
        "寄り/引き/回り込み/クレーンを使い分ける",
        "- beat_effect: 音ハメ演出（none/camera_pulse="
        "ビートでカメラが弾む/effect_pulse=スキル・スキン光が"
        "ビートで脈打つ/both）。盛り上がりはbothで派手に、"
        "静かな所はnone。キルはダウンビートに置く",
        "- viewpoint_sequence: 1ショット内で見せる視点の順序"
        "（プリセット名1〜3個）。回り込み→寄り、引き→俯瞰など"
        "局面で変える。kill_effect: キル瞬間の強調"
        "（flash/ca_pulse/bloom_burst/zoom_punch/none）を"
        "ショットごとに変える。skillshot_colorも全ショット"
        "同じ色にしない",
        "- cinema_bar_fraction: 上下黒帯の割合 0〜0.15（0=黒帯なし。"
        "画を大きく見せたい通常キルは小さく、映画的に締めたい"
        "フィナーレだけ大きく）",
    ]
    return "\n".join(l for l in lines if l)


def _loads_ai_json(text):
    """Parse AI JSON, repairing the measured failure shapes.

    montage_7: AI-MASTER died with JSONDecodeError at char 4489
    (malformed/truncated long plan) and the whole montage fell
    back to rules.  Repair: strip fences, take the outermost
    {...}, drop trailing commas, and close truncated
    strings/brackets.  Raises ValueError if still unusable.
    """
    t = str(text or "").strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:].strip()
    start = t.find("{")
    if start < 0:
        raise ValueError("AI response has no JSON object")
    t = t[start:]
    for cand in (t, re.sub(r",\s*([}\]])", r"\1", t)):
        try:
            return json.loads(cand)
        except ValueError:
            pass
        try:
            # fix111: extra data after first object (measured)
            obj, _ = json.JSONDecoder().raw_decode(cand)
            return obj
        except ValueError:
            pass
    # Truncated: walk once, tracking string/escape, then close.
    stack, in_str, esc = [], False, False
    for ch in t:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append(ch)
        elif ch in "}]":
            if stack:
                stack.pop()
    cand = t.rstrip()
    if in_str:
        cand += '"'
    cand = re.sub(r",\s*$", "", cand)
    cand = re.sub(r':\s*$', ': null', cand)
    cand += "".join("}" if c == "{" else "]"
                    for c in reversed(stack))
    cand = re.sub(r",\s*([}\]])", r"\1", cand)
    return json.loads(cand)


def _post_ollama(payload, url, timeout):
    """fix104: /api/chat + 空think prefill + streaming。

    montage_6 の連鎖timeout真因: stream=False + urlopen timeout
    はクライアントが諦めるだけで Ollama 側の生成は続き、次の
    AI director / critic 呼び出しがキュー待ちで全部 timeout
    した。streaming で読み、deadline 超過時は接続を閉じて
    サーバー側生成も止める。qwen3 は think:false を無視する
    個体があるため critic (fix103) と同じ prefill を使う。
    """
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError(f"invalid Ollama URL: {url!r}")
    timeout = max(1.0, min(3600.0, _finite(timeout, AI_TIMEOUT)))
    payload = dict(payload)
    payload["stream"] = True
    req = urllib.request.Request(
        f"{url}/api/chat",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    import time as _time
    deadline = _time.monotonic() + timeout
    chunks, total = [], 0
    # socket timeout は残り時間に合わせ、deadline で確実に切る
    with urllib.request.urlopen(req, timeout=timeout) as r:
        while True:
            remaining = deadline - _time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"AI timeout after {timeout:.0f}s "
                    "(stream closed, server generation cancelled)")
            try:
                r.fp.raw._sock.settimeout(max(1.0, remaining))
            except Exception:
                pass
            if not hasattr(r, "readline"):
                raw = r.read()
                body = json.loads(raw) if raw else {}
                msg = (body.get("message") or {}) if isinstance(
                    body, dict) else {}
                chunks.append(msg.get("content")
                              or body.get("response") or "")
                break
            line = r.readline(1_000_001)
            if not line:
                break
            total += len(line)
            if total > 4_000_000:
                raise ValueError("ollama response too large")
            try:
                body = json.loads(line)
            except ValueError:
                continue
            if not isinstance(body, dict):
                continue
            msg = body.get("message") or {}
            piece = msg.get("content") or body.get("response") or ""
            if isinstance(piece, str):
                chunks.append(piece)
            if body.get("done"):
                break
    response = "".join(chunks).strip()
    if not response:
        raise ValueError("ollama response is empty/not text")
    return _loads_ai_json(response)


def _ollama_payload(prompt, model):
    """Build the one-shot director request.

    keep_alive=0 makes Ollama unload the model as soon as the response is
    complete.  The GTX 1070 Ti has 8GB, so the director must not stay
    resident while the renderer and then the VLM critic run.  think=false
    is mandatory for qwen3 models (otherwise the JSON answer can be empty).
    """
    model = str(model or AI_MODEL)
    messages = [{"role": "user", "content": "/no_think\n" + str(prompt)}]
    if "qwen3" in model.lower():
        # fix104: 空think prefill (critic fix103 と同じ)。thinking
        # に生成枠を食われて空応答/timeout になるのを防ぐ。
        messages.append({"role": "assistant",
                         "content": "<think>\n\n</think>\n\n"})
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,  # _post_ollama がstreaming化する
        "format": "json",
        "keep_alive": 0,
        # fix104: predict 2600 は長すぎて45秒timeoutの主因。
        # 5ショット分の演出JSONは1600で足りる。
        "options": {"temperature": 0.3, "num_predict": 1600,
                    "num_ctx": 8192},
    }
    if "qwen3" in model.lower():
        payload["think"] = False
    return payload


def _ask_ollama(prompt, model, url, timeout, num_predict=None):
    model = str(model or AI_MODEL)
    url = str(url or OLLAMA_URL).rstrip("/")
    payload = _ollama_payload(prompt, model)
    if num_predict:
        payload["options"] = dict(payload.get("options") or {},
                                  num_predict=int(num_predict))
    # All local model calls share one lock.  The pipeline is sequential
    # already, but this also protects direct/parallel callers from asking
    # Ollama to load the director and critic models at the same time.
    with MODEL_LOCK:
        try:
            return _post_ollama(payload, url, timeout)
        except urllib.error.HTTPError as e:
            if e.code == 400 and ("think" in payload or "format" in payload):
                # qwen3-janetto-text-v2 は /api/chat + format=json で
                # Ollama が sampler 初期化に失敗し HTTP400 を返す実測
                # (2026-12-19)。think -> format の順に外して再試行する。
                payload.pop("think", None)
                try:
                    return _post_ollama(payload, url, timeout)
                except urllib.error.HTTPError as e2:
                    if e2.code == 400 and "format" in payload:
                        payload.pop("format", None)
                        return _post_ollama(payload, url, timeout)
                    raise
            if e.code >= 500:
                # fix101実測: 長いマスタープロンプトでOllamaが
                # HTTP500を返すことがある。予測枠を絞って1回だけ
                # 再試行し、それでも駄目ならルールfallback。
                payload["options"] = {
                    "temperature": 0.3, "num_predict": 900,
                    "num_ctx": 6144}
                return _post_ollama(payload, url, timeout)
            raise


def _validate_and_apply(shot_plan, ai_result):
    if not isinstance(shot_plan, dict):
        return shot_plan
    if not isinstance(ai_result, dict):
        ai_result = {}
    try:
        from .camera_presets import CAMERA_PRESETS
        valid_presets = set(CAMERA_PRESETS.keys())
    except ImportError:
        valid_presets = set()
    ai_shots = ai_result.get("shots")
    by_id = {row.get("shot_id"): row
             for row in (ai_shots if isinstance(ai_shots, list)
                         else [])
             if isinstance(row, dict)
             and isinstance(row.get("shot_id"), (str, int))}
    applied, skipped = 0, 0
    banned_fields = set()
    plan_shots = shot_plan.get("shots")
    for shot in (plan_shots if isinstance(plan_shots, list)
                 else []):
        if not isinstance(shot, dict) or "shot_id" not in shot:
            skipped += 1
            continue
        try:
            ai = by_id.get(shot["shot_id"])
        except TypeError:  # unhashable shot_id
            ai = None
        if not ai:
            skipped += 1
            continue
        if ai.get("tier") in VALID_TIERS:
            shot["ai_tier"] = ai["tier"]
            applied += 1
        if ai.get("lut") in VALID_LUTS:
            shot["ai_lut"] = ai["lut"]
            applied += 1
        preset = ai.get("camera_preset")
        if isinstance(preset, str) and preset in valid_presets:
            shot["ai_camera_preset"] = preset
            if isinstance(shot.get("camera"), dict):
                shot["camera"]["style"] = preset
            applied += 1
        elif ai.get("camera_style") in VALID_CAMERA_STYLES:
            mapped = _STYLE_TO_PRESET.get(ai["camera_style"])
            if mapped:
                shot["ai_camera_preset"] = mapped
                if isinstance(shot.get("camera"), dict):
                    shot["camera"]["style"] = mapped
                applied += 1
        cd = ai.get("camera_distance_mult")
        if _is_number(cd):
            shot["ai_camera_distance_mult"] = round(
                max(0.75, min(1.35, cd)), 3)
            applied += 1
        # fix98 AI camera: angle / pitch / tracking target, clamped
        yaw_off = ai.get("camera_yaw_offset_deg")
        if _is_number(yaw_off):
            shot["ai_camera_yaw_offset_deg"] = round(
                max(-30.0, min(30.0, yaw_off)), 2)
            applied += 1
        pitch = ai.get("camera_pitch_deg")
        if _is_number(pitch):
            shot["ai_camera_pitch_deg"] = round(
                max(40.0, min(60.0, pitch)), 2)
            applied += 1
        if ai.get("camera_track_target") in VALID_TRACK_TARGETS:
            shot["ai_camera_track_target"] = ai["camera_track_target"]
            applied += 1
        # fix108: AI decides kill-target focus blend; program clamps
        # to sum 1.0 only (no creative hardcoding in the program).
        tf = ai.get("target_focus")
        if isinstance(tf, dict) and _is_number(tf.get("killer")) \
                and _is_number(tf.get("victim")):
            kw = max(0.0, float(tf["killer"]))
            vw = max(0.0, float(tf["victim"]))
            if kw + vw > 0:
                shot["ai_target_focus"] = {
                    "killer": round(kw / (kw + vw), 3),
                    "victim": round(vw / (kw + vw), 3)}
                applied += 1
        fb = ai.get("target_focus_fallback")
        if fb in ("killer_only", "victim_only", "raise"):
            shot["ai_target_focus_fallback"] = fb
            applied += 1
        ps = ai.get("punch_strength")
        if _is_number(ps):
            shot["ai_punch"] = round(max(0.04, min(0.30, ps)), 3)
            applied += 1
        if ai.get("transition_in") in VALID_TRANSITIONS:
            shot["ai_transition"] = ai["transition_in"]
            applied += 1
        slow = ai.get("speed_ramp_slow")
        if _is_number(slow):
            slow = max(0.50, min(0.85, slow))
            ramp = shot.get("speed_ramp")
            if not isinstance(ramp, dict):
                ramp = {}
                shot["speed_ramp"] = ramp
            segs = ramp.get("segments")
            if not isinstance(segs, list):
                segs = []
                ramp["segments"] = segs
            if len(segs) >= 2 and isinstance(segs[1], dict):
                segs[1]["speed"] = round(slow, 3)
                applied += 1
        # Banned effects are ignored even when an old prompt/cache or a
        # creative model still emits them.  They must never reach render.
        banned_fields.update(
            key for key in ("text", "rgbashift", "vignette", "grain")
            if key in ai)
        sc = ai.get("skillshot_color")
        if sc in VALID_SS_COLORS:
            shot["ai_skillshot_color"] = sc
            applied += 1
        bo = ai.get("bloom_opacity")
        if _is_number(bo):
            shot["ai_bloom_opacity"] = round(
                max(0.0, min(0.25, bo)), 3)
            applied += 1
        sh = ai.get("shake")
        if _is_number(sh):
            shot["ai_shake"] = round(max(0.0, min(1.5, sh)), 2)
            applied += 1
        fb = ai.get("flash_brightness")
        if _is_number(fb):
            shot["ai_flash_brightness"] = round(
                max(0.0, min(0.25, fb)), 3)
            applied += 1
        # fix99: colour / speed / skillshot emphasis are AI calls too.
        sat = ai.get("saturation")
        if _is_number(sat):
            shot["ai_saturation"] = round(
                max(0.80, min(1.80, sat)), 3)  # render caps at 1.35 (anti-purple)
            applied += 1
        con = ai.get("contrast")
        if _is_number(con):
            shot["ai_contrast"] = round(
                max(0.90, min(1.30, con)), 3)
            applied += 1
        fast = ai.get("speed_ramp_fast")
        if _is_number(fast):
            fast = round(max(1.00, min(1.40, fast)), 3)
            shot["ai_speed_fast"] = fast
            ramp = shot.get("speed_ramp")
            segs = ramp.get("segments") if isinstance(ramp, dict) else None
            if isinstance(segs, list) and segs and isinstance(segs[0], dict) \
                    and _finite(segs[0].get("speed"), 1.0) >= 1.0:
                segs[0]["speed"] = fast
            applied += 1
        emph = ai.get("skillshot_emphasis")
        if _is_number(emph):
            emph = round(max(0.0, min(1.0, emph)), 3)
            shot["ai_skillshot_emphasis"] = emph
            # fix110: saturation/bloom are separate AI fields
            # (required); never derive them in the program.
            applied += 1
        _vp = ai.get("viewpoint_sequence")
        if isinstance(_vp, list) and 1 <= len(_vp) <= 3 and all(
                isinstance(v, str) and v in valid_presets
                for v in _vp):
            shot["ai_viewpoint_sequence"] = list(_vp)
            applied += 1
        if ai.get("kill_effect") in VALID_KILL_EFFECTS:
            shot["ai_kill_effect"] = ai["kill_effect"]
            applied += 1
        if ai.get("beat_effect") in VALID_BEAT_EFFECTS:
            shot["ai_beat_effect"] = ai["beat_effect"]
            applied += 1
        if ai.get("camera_mode") in VALID_CAMERA_MODES:
            shot["ai_camera_mode"] = ai["camera_mode"]
            applied += 1
        if isinstance(ai.get("camera_segments"), list):
            shot["ai_camera_segments"] = ai["camera_segments"][:4]
            applied += 1
        if isinstance(ai.get("camera_keyframes"), list):
            shot["ai_camera_keyframes"] = ai["camera_keyframes"][:8]
            applied += 1
        if ai.get("motion_blur") in VALID_MOTION_BLUR:
            shot["ai_motion_blur"] = ai["motion_blur"]
            applied += 1
        bar = ai.get("cinema_bar_fraction")
        if _is_number(bar):
            shot["ai_cinema_bar_fraction"] = round(
                max(0.0, min(0.15, bar)), 3)
            applied += 1
        if ai.get("reason"):
            reasons = shot.get("ai_reasons")
            if not isinstance(reasons, list):
                reasons = []
                shot["ai_reasons"] = reasons
            reasons.append(str(ai["reason"])[:200])
    # fix110: tier is an AI decision; an all-quiet plan is the
    # AI's call (prompt already forbids it), never rewritten here.
    quiet_fixed = 0
    mood = ai_result.get("mood")
    shot_plan["ai_director"] = {
        "enabled": True,
        "model": AI_MODEL,
        "mood": mood[:64] if isinstance(mood, str) else None,
        "applied_fields": applied,
        "skipped_shots": skipped,
        "banned_fields_ignored": sorted(banned_fields),
        "quiet_all_fixed": quiet_fixed,
    }
    return shot_plan


def apply_ai_director(shot_plan, cfg, progress=print):
    progress = _safe_progress(progress)
    if not isinstance(shot_plan, dict):
        return shot_plan
    if not isinstance(cfg, dict):
        cfg = {}
    if not AI_DIRECTOR_ENABLED:
        progress("  [AI] disabled (MONTAGE_AI_DIRECTOR=0)")
        shot_plan["ai_director"] = {
            "enabled": False, "reason": "env_disabled"}
        return shot_plan
    if not cfg.get("ai_director", True):
        progress("  [AI] disabled (config ai_director=False)")
        shot_plan["ai_director"] = {
            "enabled": False, "reason": "config_disabled"}
        return shot_plan
    try:
        key = _cache_key(shot_plan)
        n_plan = len(shot_plan.get("shots") or [])
        cached = _cache_get(key)
        if cached:
            missing = missing_required_ai_fields(cached, n_plan)
            if not missing:
                progress(f"  [AI] cache hit (key={key})")
                return _validate_and_apply(shot_plan, cached)
            progress(
                "  [AI] cache rejected (missing required AI "
                f"fields: {', '.join(missing[:8])}), re-asking AI")
        prompt = _build_prompt(shot_plan)
        progress(f"  [AI] asking {AI_MODEL} at {OLLAMA_URL}...")
        ai_result = _ask_ollama(
            prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
        if not isinstance(ai_result, dict):
            raise ValueError(f"not a dict: {type(ai_result)}")
        missing = missing_required_ai_fields(ai_result, n_plan)
        if missing:
            progress(
                "  [AI] missing required fields "
                f"({', '.join(missing[:8])}), correction retry")
            ai_result = _ask_ollama(
                _correction_prompt(prompt, missing),
                AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
            if not isinstance(ai_result, dict):
                raise ValueError(f"not a dict: {type(ai_result)}")
            missing = missing_required_ai_fields(
                ai_result, n_plan)
            if missing:
                raise ValueError(
                    "AI omitted required fields after retry: "
                    + ", ".join(missing[:12]))
        ai_shots = ai_result.get("shots")
        n = len(ai_shots) if isinstance(ai_shots, list) else 0
        progress(f"  [AI] response ok ({n} shots, "
                 f"mood={ai_result.get('mood')})")
        _cache_set(key, ai_result)
        return _validate_and_apply(shot_plan, ai_result)
    except Exception as exc:
        progress(f"  [AI] FAILED ({type(exc).__name__}: {exc}), "
                 f"AI-required: aborting without creating clips")
        shot_plan["ai_director"] = {
            "enabled": False,
            "model": AI_MODEL,
            "error": f"{type(exc).__name__}: {exc}"[:200],
            "aborted": True,
        }
        raise RuntimeError(
            f"AI director failed ({AI_MODEL}): "
            f"{type(exc).__name__}: {exc}") from exc


# ------------------------------------------------------------------
# fix99: AI master plan.  The AI decides the music segment, the
# kill selection/order and every shot's presentation BEFORE any
# rule-based selection runs.  The program only validates/clamps
# (safe bounds, beat snap, duration range) and executes.
# ------------------------------------------------------------------

def _master_shot_seconds(cfg):
    cfg = cfg if isinstance(cfg, dict) else {}
    pre = _finite(cfg.get("pre_kill_seconds"), 4.0)
    post = _finite(cfg.get("post_kill_seconds"), 1.2)
    return max(1.6, min(12.0, pre + post))


def _master_target_range(cfg, total):
    cfg = cfg if isinstance(cfg, dict) else {}
    rng = cfg.get("target_duration_seconds")
    lo = hi = None
    if isinstance(rng, (list, tuple)) and len(rng) >= 2:
        lo, hi = _finite(rng[0], 20.0), _finite(rng[1], 40.0)
    if lo is None:
        lo, hi = 20.0, 40.0
    lo, hi = max(5.0, min(lo, hi)), max(5.0, max(lo, hi))
    if total > 0:
        hi = min(hi, total)
        lo = min(lo, hi)
    return lo, hi


def summarize_music_analysis(analysis):
    """Measured music facts handed to the AI to interpret.

    The program only measures (BPM/beats/downbeats/energy peaks);
    what the structure means and where cuts/kills land is the
    AI's call (fix101)."""
    analysis = analysis if isinstance(analysis, dict) else {}
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    beats = [b for b in (analysis.get("beats") or [])
             if _is_number(b) and 0.0 <= b <= total]
    downbeats = [b for b in (analysis.get("downbeats") or [])
                 if _is_number(b) and 0.0 <= b <= total]
    curve = [_finite(v, 0.5)
             for v in (analysis.get("energy_curve") or [])]
    period = None
    if len(beats) >= 2:
        gaps = sorted(beats[i + 1] - beats[i]
                      for i in range(len(beats) - 1)
                      if 0.2 < beats[i + 1] - beats[i] < 1.5)
        if gaps:
            period = round(gaps[len(gaps) // 2], 3)
    peaks, quiet = [], []
    if curve and total > 0:
        # energy_curve is ~2 samples/sec; report 5s buckets
        per = max(1, int(round(5.0 / max(total / len(curve), 1e-6))))
        buckets = []
        for i in range(0, len(curve), per):
            seg = curve[i:i + per]
            buckets.append((round(i * total / len(curve), 1),
                            round(sum(seg) / len(seg), 2)))
        peaks = [t for t, v in sorted(
            buckets, key=lambda x: -x[1])[:5]]
        peaks.sort()
        quiet = [t for t, v in sorted(
            buckets, key=lambda x: x[1])[:3]]
        quiet.sort()
        climax_t = max(buckets, key=lambda x: x[1])[0] if buckets else None
    else:
        climax_t = None
    return {
        "duration": round(total, 1),
        "bpm": round(_finite(analysis.get("bpm"), 120.0), 1),
        "beat_period_s": period,
        "beats": len(beats),
        "downbeats_at": [round(float(d), 1)
                         for d in downbeats[:60]],
        "energy_peaks_at": peaks,
        "quiet_at": quiet,
        "climax_candidate_at": climax_t,
        "engine": str(analysis.get("engine") or "?")[:32],
    }


def _clamp_num(value, lo, hi, default):
    return round(max(lo, min(hi, _finite(value, default))), 3)


def validate_edit_output_plan(result, n_shots, total):
    """Clamp the AI music interpretation / edit / output plan.

    Missing pieces stay None so execution falls back per-field
    to the previous rule values instead of discarding the whole
    AI direction."""
    result = result if isinstance(result, dict) else {}
    interp_raw = result.get("music_interpretation")
    interp = None
    if isinstance(interp_raw, dict) and interp_raw:
        interp = {
            "structure": str(interp_raw.get("structure") or "")[:200],
            "climax_time": (_clamp_num(
                interp_raw.get("climax_time"), 0.0,
                max(total, 0.0), 0.0)
                if _is_number(interp_raw.get("climax_time"))
                else None),
            "drop_time": (_clamp_num(
                interp_raw.get("drop_time"), 0.0,
                max(total, 0.0), 0.0)
                if _is_number(interp_raw.get("drop_time"))
                else None),
            "energy_arc": str(
                interp_raw.get("energy_arc") or "")[:200],
            "reason": str(interp_raw.get("reason") or "")[:300],
        }
    edit_raw = result.get("edit_plan")
    edit = []
    if isinstance(edit_raw, list):
        for i in range(n_shots):
            row = edit_raw[i] if i < len(edit_raw) else None
            if not isinstance(row, dict):
                edit.append({})
                continue
            e = {}
            if _is_number(row.get("shot_duration_seconds")):
                e["shot_duration_seconds"] = _clamp_num(
                    row["shot_duration_seconds"], 3.2, 7.5, 5.2)
            if _is_number(row.get("pre_kill_seconds")):
                e["pre_kill_seconds"] = _clamp_num(
                    row["pre_kill_seconds"], 2.0, 5.5, 4.0)
            if row.get("cut_on") in VALID_CUT_ON:
                e["cut_on"] = row["cut_on"]
            if row.get("kill_on") in VALID_KILL_ON:
                e["kill_on"] = row["kill_on"]
            if row.get("transition_in") in VALID_TRANSITIONS:
                e["transition_in"] = row["transition_in"]
            if _is_number(row.get("transition_seconds")):
                # Aimin rule: crossfade never exceeds 0.15s
                e["transition_seconds"] = _clamp_num(
                    row["transition_seconds"], 0.0, 0.15, 0.15)
            if row.get("source") in VALID_SOURCES:
                e["source"] = row["source"]
            if row.get("reason"):
                e["reason"] = str(row["reason"])[:200]
            edit.append(e)
    out_raw = result.get("output_plan")
    output = None
    if isinstance(out_raw, dict) and out_raw:
        output = {}
        if _is_number(out_raw.get("fade_in_seconds")):
            output["fade_in_seconds"] = _clamp_num(
                out_raw["fade_in_seconds"], 0.0, 1.5, 0.5)
        if _is_number(out_raw.get("fade_out_seconds")):
            output["fade_out_seconds"] = _clamp_num(
                out_raw["fade_out_seconds"], 0.3, 2.5, 1.0)
        if _is_number(out_raw.get("bgm_volume")):
            output["bgm_volume"] = _clamp_num(
                out_raw["bgm_volume"], 0.25, 0.90, 0.55)
        if _is_number(out_raw.get("game_volume")):
            output["game_volume"] = _clamp_num(
                out_raw["game_volume"], 0.20, 1.30, 0.90)
        if out_raw.get("sfx_ducking") in VALID_SFX_DUCKING:
            output["sfx_ducking"] = out_raw["sfx_ducking"]
        if _is_number(out_raw.get("beat_pulse")):
            output["beat_pulse"] = _clamp_num(
                out_raw["beat_pulse"], 0.0, 1.0, 0.5)
        if out_raw.get("reason"):
            output["reason"] = str(out_raw["reason"])[:200]
        if not output:
            output = None
    return interp, edit, output


def build_master_prompt(analysis, kills, cfg):
    """Prompt where the AI is the director of everything."""
    analysis = analysis if isinstance(analysis, dict) else {}
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    lo, hi = _master_target_range(cfg, total)
    shot_s = _master_shot_seconds(cfg)
    curve = analysis.get("energy_curve") or []
    # Energy in 5-second buckets with timestamps, so the AI can
    # actually choose where the music segment starts.
    buckets = []
    if isinstance(curve, (list, tuple)) and curve and total > 0:
        per = max(1, int(round(5.0 / max(total / len(curve), 1e-6))))
        for i in range(0, len(curve), per):
            seg = [_finite(v, 0.5) for v in curve[i:i + per]]
            t = i * total / len(curve)
            buckets.append(f"{t:.0f}s:{sum(seg) / len(seg):.2f}")
    try:
        from .camera_presets import (
            preset_menu_text, get_preset_names)
        preset_options = preset_menu_text()
        preset_names = "|".join(get_preset_names())
    except ImportError:
        preset_options = "  - orbit_right"
        preset_names = "orbit_right"
    lines = [
        JANETTO_STYLE_DOC, "",
        "あなたはLeague of Legendsモンタージュの演出家です。",
        "音楽解析の解釈・音楽区間・使うキルと順番・音ハメ編集"
        "（各ショットの長さ、カット位置、キルを置くビート、"
        "遷移）・出力構成（フェード、BGM/ゲーム音量、"
        "multiangleの素材選択）・カメラ・エフェクト・色味・"
        "スロー/加速・スキルショット強調まで、全ての演出を"
        "あなたが決めてください。プログラムは撮影・HUD消し・"
        "追従と音楽の測定（BPM/ビート/エネルギー計算）、"
        "あなたの編集/出力計画の実行・安全範囲へのクランプ"
        "だけを行います。",
        "",
        "# 音楽",
        f"- 全長: {total:.1f}秒, BPM: "
        f"{_finite(analysis.get('bpm'), 120.0):.0f}",
        f"- 使う区間の長さ: {lo:.0f}〜{hi:.0f}秒の範囲で決める",
        f"- 1ショット約{shot_s:.1f}秒。kill_orderは原則"
        f"{min(len(kills), max(1, int(hi // shot_s)))}個"
        f"（最低{max(1, int(lo // shot_s))}個、最後がフィナーレ）"
        "選ぶこと。キル候補が十分あるのに少なく絞ると、拾われない"
        "キルが増えてモンタージュにならない。音楽区間もキル数に"
        "合う長さにすること。区間長とキル数が合わない計画は不可",
        f"- エネルギー(5秒ごと): {' '.join(buckets[:120])}",
        "- ダウンビート時刻(秒): " + " ".join(
            f"{_finite(b, 0.0):.1f}" for b in
            (analysis.get("downbeats") or [])[:80])
        + "（キルはダウンビート、 カットはビートに置く。 "
        "BPM200級は倍テンポの可能性、ダウンビート間隔を正とする）",
        f"- 解析要約: {summarize_music_analysis(analysis)}",
        "- まず音楽を解釈すること（構成、クライマックス/ドロップ"
        "の位置、エネルギーの弧）。盛り上がりに一番強いキルが"
        "来るよう、区間の開始位置とキル順を組むこと",
        "- 解析要約のenergy_peaks_at/climax_candidate_atが実測の"
        "盛り上がり。解釈はそれに合わせ、区間はピークを含むよう"
        "選ぶこと。出力形式の数値はプレースホルダでコピー禁止。"
        "ショットごとに長さ・遷移・素材・カメラを変えること",
        "- music_interpretationのclimax_time/drop_timeとreasonに"
        "書く時刻は、選んだ区間（music_start〜music_start+"
        "music_duration）の中に収めること。区間外の盛り上がりを"
        "理由に書かない（区間と理由のずれ禁止）",
        "- 音ハメ: カットとキル瞬間をダウンビート/ビートに置く"
        "かショットごとに決める。ただし1戦闘ワンカットが核で、"
        "戦闘をビートごとに細切れにしないこと",
        "",
        "# キル候補（番号で選ぶ）",
    ]
    for i, k in enumerate(kills[:80]):
        lines.append(
            f"- {i}: kill@{_finite(k.get('time'), 0.0):.1f}s, "
            f"skillshot={bool(k.get('skillshot'))}, "
            f"multi_kill={max(1, min(99, int(_finite(k.get('multi_kill_count'), 1))))}, "
            f"killer={str(k.get('killer') or '?')[:48]}, "
            f"victim={str(k.get('victim') or '?')[:48]}")
    lines += [
        "",
        "# カメラプリセット",
        preset_options,
        "",
        "# 出力形式（JSONのみ、説明文不要）",
        "{",
        '  "mood": "energetic|cinematic|dramatic",',
        '  "music_start": <開始秒>,',
        '  "music_duration": <区間秒>,',
        '  "kill_order": [<キル候補の番号>, ...],',
        '  "music_interpretation": {"structure": "構成の解釈",'
        ' "climax_time": <秒>, "drop_time": <秒>,'
        ' "energy_arc": "エネルギーの弧", "reason": "理由"},',
        '  "edit_plan": [{"shot_duration_seconds": 5.2,'
        ' "pre_kill_seconds": 4.0,'
        ' "cut_on": "downbeat|beat|energy_peak|free",'
        ' "kill_on": "downbeat|beat|free",'
        ' "transition_in": "fade|fadeblack|wipeleft",'
        ' "transition_seconds": 0.15,'
        ' "source": "recording|replay|auto"}],',
        '  "output_plan": {"fade_in_seconds": 0.5,'
        ' "fade_out_seconds": 1.0, "bgm_volume": 0.55,'
        ' "game_volume": 0.90, "beat_pulse": 0.5, "sfx_ducking": "none|low|medium|strong",'
        ' "reason": "理由"},',
        '  "shots": [',
        '    {',
        '      "tier": "quiet|medium|hot",',
        '      "lut": "warm|greencut|sun",',
        f'      "camera_preset": "{preset_names}",',
        '      "camera_distance_mult": 1.25,',
        '      "camera_yaw_offset_deg": 0,',
        '      "camera_pitch_deg": 42,',
        '      "camera_track_target": "protagonist|victim|midpoint",',
        '      "target_focus": {"killer": 0.7, "victim": 0.3},',
        '      "target_focus_fallback": "killer_only|victim_only|raise",',
        '      "punch_strength": 0.10,',
        '      "transition_in": "fade|fadeblack|wipeleft",',
        '      "speed_ramp_fast": 1.08,',
        '      "speed_ramp_slow": 0.60,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "skillshot_emphasis": 0.7,',
        '      "saturation": 1.08,',
        '      "contrast": 1.08,',
        '      "bloom_opacity": 0.16,',
        '      "shake": 0.8,',
        '      "flash_brightness": 0.15,',
        '      "cinema_bar_fraction": 0.06,',
        '      "viewpoint_sequence": ["wide_establish", "push_in"],',
        '      "kill_effect": "flash|ca_pulse|bloom_burst|zoom_punch|none",',
        '      "beat_effect": "none|camera_pulse|effect_pulse|both",',
        '      "camera_mode": "preset|free",',
        '      "camera_keyframes": [{"beat_offset": 0, "yaw": 0, "pitch": 48, "dist": 2100, "easing": "smoothstep"}],',
        '      "motion_blur": "none|low|medium|strong"',
        '    }',
        '  ],',
        '  "reason": "全体の構成理由を日本語で"',
        "}",
        "",
        "# 判断基準",
        "- beat_effectは音ハメ演出（camera_pulse/effect_pulse/"
        "both/none）。クライマックスはbothで派手に",
        "- viewpoint_sequenceは1ショット内の視点順序（1〜3個）、"
        "kill_effectはキル瞬間の強調。どちらもショットごとに"
        "変え、skillshot_colorを全ショット同じ色にしない",
        f"- kill_orderの番号は0〜{max(0, len(kills) - 1)}の範囲内のみ。"
        "出力形式の<...>はプレースホルダで、数値をコピーしないこと",
        "- shotsとedit_planはkill_orderと同じ個数・同じ順番で返す",
        "- shot_duration_seconds 3.2〜7.5、pre_kill_seconds "
        "2.0〜5.5（キル前を十分見せる）。合計が音楽区間に"
        "収まるよう配分する。finaleは余韻長め",
        "- transition_seconds 0〜0.15。sourceはmultiangle版の"
        "素材選択（録画=実プレイ原寸、replay=3D撮影）。"
        "replayonly版は常に3D",
        "- output_plan: fade_in 0〜1.5秒、fade_out 0.3〜2.5秒"
        "（終わりは決め画保持/引きの余韻、ブツ切り禁止）、"
        "bgm_volume 0.25〜0.90、game_volume 0.20〜1.30、"
        "beat_pulse 0〜1",
        "- openingはmedium基本、finale（最後）はhot必須で"
        "一番強いキル（マルチ/スキルショット）を置く",
        "- 全ショットをquietにしない。音楽エネルギーが高い"
        "位置のショットはhot/medium",
        "- スキルショットはskillshot_emphasis高め、lut=sun、"
        "camera_preset=close_quarterまたはpush_in、"
        "saturation/bloomでスキル・スキンVFXを強調",
        "- camera_yaw_offset_deg -30〜30、camera_pitch_deg "
        "40〜60（通常40-45、ワイド/フィナーレだけ50-55。"
        "全ショット俯瞰にしない）、camera_distance_mult "
        "0.75〜1.35（基本は広く1.15-1.35、決めどころだけ寄る。"
        "ずっと近い画禁止）。カメラ速度2.5度/秒以下・HUD非表示は"
        "プログラム側で必ず守る。主人公と被害者の2人が画に入る"
        "よう焦点と距離もプログラムが保証する（主人公だけの"
        "アップ禁止）",
        "- 色味はあなたが決める: saturation 0.95-1.15、"
        "contrast 0.98-1.12、bloom_opacity 0.05-0.22、"
        "flash_brightness 0.05-0.20。紫一色・白飛び禁止",
        "- speed_ramp_fast 1.00〜1.12（キル前加速、早送りにしない）、"
        "speed_ramp_slow 0.50〜0.85（キル瞬間スロー）",
        "- 文字・フィルムグレイン・色収差・ビネットは禁止",
        "- shots/edit_plan/output_plan/music_interpretationの"
        "全フィールド必須。欠けると訂正再質問の後、作成停止になる",
        "- camera_presetを3ショット連続で同じにしない",
        "- cinema_bar_fraction: 上下黒帯 0〜0.15（通常は小さく、"
        "フィナーレだけ大きく）",
    ]
    return "\n".join(l for l in lines if l)


def validate_master_plan(result, analysis, kills, cfg):
    """Clamp the AI master plan to executable bounds.

    Returns None when unusable (caller falls back to rules and
    says so).  Music start/duration and kill order are the AI's;
    only range/beat safety is enforced here.
    """
    if not isinstance(result, dict):
        return None
    analysis = analysis if isinstance(analysis, dict) else {}
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    if not kills:
        return None
    total = max(0.0, _finite(analysis.get("duration"), 0.0))
    if total <= 0:
        return None
    lo, hi = _master_target_range(cfg, total)
    shot_s = _master_shot_seconds(cfg)
    duration = _finite(result.get("music_duration"), 0.0)
    if duration <= 0:
        return None
    duration = max(lo, min(hi, duration))
    start = _finite(result.get("music_start"), -1.0)
    if start < 0:
        return None
    start = max(0.0, min(start, max(0.0, total - duration)))
    # Snap the AI-chosen start to the nearest downbeat/beat the
    # program measured (execution detail, +-0.6s only).
    grid = [b for b in (analysis.get("downbeats")
                        or analysis.get("beats") or [])
            if _is_number(b) and 0.0 <= b <= total - duration]
    if grid:
        near = min(grid, key=lambda b: abs(b - start))
        if abs(near - start) <= 0.6:
            start = float(near)
    order_raw = result.get("kill_order")
    if not isinstance(order_raw, list) or not order_raw:
        return None
    order, seen = [], set()
    for idx in order_raw:
        if isinstance(idx, bool) or not isinstance(idx, (int, float)):
            continue
        idx = int(idx)
        if 0 <= idx < len(kills) and idx not in seen:
            seen.add(idx)
            order.append(idx)
    if not order:
        return None
    capacity = max(1, int((duration + 1e-6) // shot_s))
    if len(order) > capacity:
        # AI picked more kills than its own segment holds: keep
        # its order, drop the overflow from the middle so the
        # opening and finale it chose survive.
        keep = capacity
        order = order[:max(1, keep - 1)] + order[-1:] \
            if keep >= 2 else order[-1:]
    elif len(order) < capacity:
        # AI picked fewer: shrink its segment to fit its picks
        # (still inside the allowed range when possible).
        duration = max(lo, min(duration, len(order) * shot_s
                                + shot_s * 0.5))
        start = max(0.0, min(start, max(0.0, total - duration)))
    shots_raw = result.get("shots")
    shots = []
    for i in range(len(order)):
        row = {}
        if isinstance(shots_raw, list) and i < len(shots_raw) \
                and isinstance(shots_raw[i], dict):
            row = dict(shots_raw[i])
        row["shot_id"] = f"shot-{i + 1:03d}"
        shots.append(row)
    mood = result.get("mood")
    interp, edit, output = validate_edit_output_plan(
        result, len(order), total)
    return {
        "music_start": round(start, 3),
        "music_duration": round(duration, 3),
        "kill_order": order,
        "shots": shots,
        "mood": mood[:64] if isinstance(mood, str) else None,
        "reason": str(result.get("reason") or "")[:300],
        # fix101: AI music interpretation / edit / output plan
        "music_interpretation": interp,
        "music_analysis_summary": summarize_music_analysis(analysis),
        "edit_plan": edit,
        "output_plan": output,
        "model": AI_MODEL,
    }


def _music_mismatch(plan):
    """AI segment vs its own interpretation mismatch (montage_5:
    chose 0-23.4s while reason cited the 20-35s peak)."""
    if not isinstance(plan, dict):
        return None
    interp = plan.get("music_interpretation") or {}
    start = _finite(plan.get("music_start"), 0.0)
    end = start + _finite(plan.get("music_duration"), 0.0)
    for key in ("climax_time", "drop_time"):
        t = interp.get(key)
        if _is_number(t) and not (start - 0.5 <= t <= end + 0.5):
            return (f"{key}={t:.1f}s が選んだ区間 "
                    f"{start:.1f}-{end:.1f}s の外")
    return None


def ask_ai_master_plan(analysis, kills, cfg, progress=print):
    """Ask the AI to direct everything.

    None = no AI plan. The AI-required main path (one_click) then stops
    with an error; only non-required callers may use rule fallback.
    """
    progress = _safe_progress(progress)
    cfg = cfg if isinstance(cfg, dict) else {}
    _fallback_note = "" if cfg.get("ai_required") else ", using rules"
    if not AI_DIRECTOR_ENABLED or not cfg.get("ai_director", True):
        progress(f"  [AI-MASTER] disabled{_fallback_note}")
        return None
    kills = [k for k in (kills or []) if isinstance(k, dict)]
    if not kills:
        return None
    try:
        key = _cache_key({"master": {
            "duration": _finite(
                (analysis or {}).get("duration"), 0.0),
            "bpm": _finite((analysis or {}).get("bpm"), 0.0),
            "kills": [[_finite(k.get("time"), 0.0),
                       bool(k.get("skillshot")),
                       int(_finite(k.get("multi_kill_count"), 1))]
                      for k in kills],
            "target": str(cfg.get("target_duration_seconds")),
        }})
        cached = _cache_get(key)
        if cached:
            plan = validate_master_plan(cached, analysis, kills, cfg)
            if plan:
                missing = missing_required_ai_fields(
                    cached, len(plan["kill_order"])) \
                    + missing_master_fields(
                        cached, len(plan["kill_order"]))
                if not missing:
                    progress(f"  [AI-MASTER] cache hit (key={key})")
                    return plan
                progress(
                    "  [AI-MASTER] cache rejected (missing "
                    "required AI fields: "
                    f"{', '.join(missing[:8])}), re-asking AI")
        prompt = build_master_prompt(analysis, kills, cfg)
        progress(f"  [AI-MASTER] asking {AI_MODEL} to direct "
                 f"music/kills/camera/effects...")
        try:
            result = _ask_ollama(prompt, AI_MODEL, OLLAMA_URL,
                                 AI_TIMEOUT, num_predict=3400)
        except Exception as exc:
            # fix105: one compact retry (short reasons, no prose)
            # before giving up -- AI failure must not silently
            # become a rule montage (montage_7 JSONDecodeError).
            progress(f"  [AI-MASTER] 失敗 ({type(exc).__name__}: "
                     f"{exc})、短縮プロンプトで1回リトライ")
            compact = prompt + (
                "\n\n# 重要: JSONのみ。reasonは各40字以内、"
                "music_interpretationの文章は各30字以内。"
                "途中で切れないよう短く返すこと。")
            result = _ask_ollama(compact, AI_MODEL, OLLAMA_URL,
                                 AI_TIMEOUT, num_predict=3400)
        plan = validate_master_plan(result, analysis, kills, cfg)
        # Quality gate (measured 2026-12-16): the model copied
        # example numbers, leaving 1 valid kill of 5.  Retry once
        # with the valid index range spelled out; still bad means
        # no AI plan (AI-required main path aborts, never a 1-shot
        # "AI" montage).
        lo_r, hi_r = _master_target_range(
            cfg, _finite((analysis or {}).get("duration"), 0.0))
        expected = min(len(kills), max(
            1, int((hi_r + 1e-6) // _master_shot_seconds(cfg))))
        if plan and len(plan["kill_order"]) < max(2, expected - 4) \
                and len(kills) >= 2:
            progress("  [AI-MASTER] kill_order too short "
                     f"({plan['kill_order']}), retrying once")
            retry_prompt = prompt + (
                f"\n\n# 訂正\n前回のkill_orderは範囲外が多く"
                f"使えませんでした。番号は0〜{len(kills) - 1}の"
                f"範囲内で、{expected}個前後選んでください。")
            first_plan, first_result = plan, result
            try:
                result = _ask_ollama(retry_prompt, AI_MODEL,
                                     OLLAMA_URL, AI_TIMEOUT)
                plan = validate_master_plan(
                    result, analysis, kills, cfg)
            except Exception as exc:
                # fix101実測: retry JSON truncated.  A usable
                # first plan (>=3 kills) beats rule fallback.
                progress(f"  [AI-MASTER] retry failed ({exc})")
                plan = None
            if not plan or len(plan["kill_order"]) < max(
                    2, expected - 1):
                # fix110: one more correction naming the minimum
                # shot count (montage_8 kept a 5-of-13 plan after a
                # single retry).  Still short -> keep the longer
                # AI plan only when it meets expected-1; otherwise
                # no AI plan (AI-required path aborts) instead of
                # silently shipping a kill-starved montage.
                try:
                    result3 = _ask_ollama(
                        prompt + (
                            f"\n\n# 訂正（2回目）\nkill_orderは"
                            f"最低{max(2, expected - 4)}個、原則"
                            f"{expected}個選んでください。番号は"
                            f"0〜{len(kills) - 1}の範囲内のみ。"
                            "音楽区間もキル数に合う長さにし、"
                            "shots/edit_planも同じ個数返すこと。"),
                        AI_MODEL, OLLAMA_URL, AI_TIMEOUT,
                        num_predict=3400)
                    plan3 = validate_master_plan(
                        result3, analysis, kills, cfg)
                except Exception as exc:
                    progress(
                        f"  [AI-MASTER] retry2 failed ({exc})")
                    plan3 = None
                _cands = [(len(p["kill_order"]), p, r)
                          for p, r in ((first_plan, first_result),
                                       (plan, result),
                                       (plan3, result3 if plan3
                                        else None))
                          if p]
                _cands.sort(key=lambda c: -c[0])
                if _cands and _cands[0][0] >= max(2, expected - 4):
                    plan, result = _cands[0][1], _cands[0][2]
                    progress(
                        "  [AI-MASTER] kill_order corrected to "
                        f"{plan['kill_order']}")
                elif _cands and _cands[0][0] >= 3 and \
                        not cfg.get("ai_required"):
                    plan, result = _cands[0][1], _cands[0][2]
                    progress(
                        "  [AI-MASTER] keeping longest AI plan "
                        f"({plan['kill_order']})")
                else:
                    progress(
                        "  [AI-MASTER] kill_order still too "
                        f"short (best="
                        f"{_cands[0][0] if _cands else 0} < "
                        f"{max(2, expected - 4)})"
                        f"{_fallback_note}")
                    return None
        if not plan:
            progress(f"  [AI-MASTER] unusable plan{_fallback_note}")
            return None
        missing = missing_required_ai_fields(
            result, len(plan["kill_order"])) \
            + missing_master_fields(result, len(plan["kill_order"]))
        if missing:
            progress(
                "  [AI-MASTER] missing required fields "
                f"({', '.join(missing[:8])}), correction retry")
            try:
                result = _ask_ollama(
                    _correction_prompt(prompt, missing),
                    AI_MODEL, OLLAMA_URL, AI_TIMEOUT,
                    num_predict=3400)
                plan = validate_master_plan(
                    result, analysis, kills, cfg)
            except Exception as exc:
                progress(
                    f"  [AI-MASTER] correction retry failed ({exc})")
                return None
            if not plan:
                progress(
                    "  [AI-MASTER] unusable plan after correction"
                    f"{_fallback_note}")
                return None
            missing = missing_required_ai_fields(
                result, len(plan["kill_order"])) \
                + missing_master_fields(
                    result, len(plan["kill_order"]))
            # fix111: correction retry must not bypass the kill
            # count gate (montage_9 shipped 5/13 this way).
            if len(plan["kill_order"]) < max(2, expected - 4) \
                    and len(kills) >= 2:
                missing.append(
                    f"kill_order[{len(plan['kill_order'])}"
                    f"<{max(2, expected - 4)}]")
            if missing:
                progress(
                    "  [AI-MASTER] AI omitted required fields "
                    "after retry: " + ", ".join(missing[:12])
                    + f"{_fallback_note}")
                return None
        mismatch = _music_mismatch(plan)
        if mismatch:
            progress(f"  [AI-EDIT] 音楽区間と解釈のずれ: {mismatch}"
                     "、訂正リトライ")
            retry_prompt = prompt + (
                f"\n\n# 訂正\n前回は{mismatch}でした。"
                "music_start/music_durationと"
                "music_interpretationのclimax_time/drop_time、"
                "reasonの時刻を一致させてください。")
            try:
                result2 = _ask_ollama(retry_prompt, AI_MODEL,
                                      OLLAMA_URL, AI_TIMEOUT)
                plan2 = validate_master_plan(
                    result2, analysis, kills, cfg)
            except Exception as exc:
                progress(f"  [AI-EDIT] retry failed ({exc}), "
                         "keeping first plan")
                plan2 = None
                if isinstance(plan.get("music_interpretation"), dict):
                    plan["music_interpretation"]["mismatch"] = mismatch
            if plan2 and not _music_mismatch(plan2):
                plan, result = plan2, result2
            elif plan2:
                plan, result = plan2, result2
                progress("  [AI-EDIT] ずれが残るため解釈に"
                         "mismatchを記録して続行")
                if isinstance(plan.get("music_interpretation"), dict):
                    plan["music_interpretation"]["mismatch"] = \
                        _music_mismatch(plan)
        _cache_set(key, result)
        progress(
            f"  [AI-MASTER] music {plan['music_start']:.1f}-"
            f"{plan['music_start'] + plan['music_duration']:.1f}s, "
            f"kills order={plan['kill_order']}, "
            f"mood={plan['mood']}")
        if plan["reason"]:
            progress(f"  [AI-MASTER] {plan['reason']}")
        interp = plan.get("music_interpretation") or {}
        if interp:
            progress(
                "  [AI-EDIT] 音楽解釈: "
                f"climax={interp.get('climax_time')}s "
                f"drop={interp.get('drop_time')}s "
                f"{interp.get('structure') or ''}")
        if plan.get("edit_plan"):
            progress(
                "  [AI-EDIT] 音ハメ編集計画: " + ", ".join(
                    f"{e.get('shot_duration_seconds', '-')}s/"
                    f"cut:{e.get('cut_on', '-')}/"
                    f"kill:{e.get('kill_on', '-')}"
                    for e in plan["edit_plan"]))
        if plan.get("output_plan"):
            progress(f"  [AI-EDIT] 出力構成: {plan['output_plan']}")
        return plan
    except Exception as exc:
        progress(f"  [AI-MASTER] FAILED "
                 f"({type(exc).__name__}: {exc}){_fallback_note}")
        return None


def apply_master_shots(shot_plan, master):
    """Apply the master plan's per-shot direction to a shot plan."""
    if not isinstance(shot_plan, dict) \
            or not isinstance(master, dict):
        return shot_plan
    rows = []
    for i, row in enumerate(master.get("shots") or []):
        row = dict(row) if isinstance(row, dict) else {}
        row.setdefault("shot_id", f"shot-{i + 1:03d}")
        rows.append(row)
    _validate_and_apply(shot_plan, {
        "mood": master.get("mood"), "shots": rows})
    for shot, erow in zip(shot_plan.get("shots") or [],
                          master.get("edit_plan") or []):
        if isinstance(shot, dict) and isinstance(erow, dict):
            shot.setdefault("ai_edit", erow)
            if erow.get("transition_seconds") is not None:
                shot["ai_transition_seconds"] = erow[
                    "transition_seconds"]
            if erow.get("transition_in"):
                shot["ai_transition"] = erow["transition_in"]
            if erow.get("source"):
                shot["ai_source"] = erow["source"]
    shot_plan["ai_master"] = {
        "music_start": master.get("music_start"),
        "music_duration": master.get("music_duration"),
        "kill_order": master.get("kill_order"),
        "reason": master.get("reason"),
        "music_interpretation": master.get("music_interpretation"),
        "music_analysis_summary": master.get(
            "music_analysis_summary"),
        "edit_plan": master.get("edit_plan"),
        "output_plan": master.get("output_plan"),
        "model": master.get("model") or AI_MODEL,
    }
    if master.get("output_plan"):
        shot_plan["ai_output_plan"] = master["output_plan"]
    return shot_plan


def status():
    if not AI_DIRECTOR_ENABLED:
        return {"available": False, "reason": "disabled"}
    try:
        if not OLLAMA_URL.lower().startswith(
                ("http://", "https://")):
            raise ValueError(f"invalid Ollama URL: {OLLAMA_URL!r}")
        req = urllib.request.Request(f"{OLLAMA_URL}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read(1_000_001))
        raw_models = (tags.get("models")
                      if isinstance(tags, dict) else None)
        models = [m["name"] for m in
                  (raw_models if isinstance(raw_models, list)
                   else [])
                  if isinstance(m, dict)
                  and isinstance(m.get("name"), str)]
        base = AI_MODEL.split(":")[0]
        has_model = any(m == AI_MODEL
                        or m.startswith(base + ":")
                        for m in models)
        return {"available": has_model, "url": OLLAMA_URL,
                "model": AI_MODEL, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}