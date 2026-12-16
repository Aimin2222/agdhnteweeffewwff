"""AI director for montage decisions (fix86; fix98 AI camera)."""
# fix98: AI decides per-shot camera preset / yaw angle / pitch /
# distance / tracking target; program clamps to safe bounds
# (yaw offset +-30deg, pitch 40-60deg, dist mult 0.75-1.35,
# angular rate 2.5deg/s, distance floor 950, HUD always hidden).
from __future__ import annotations

import hashlib
import json
import math
import os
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
    "MONTAGE_AI_MODEL", "").strip() or "qwen3:4b"
OLLAMA_URL = (os.environ.get(
    "MONTAGE_OLLAMA_URL", "").strip().rstrip("/")
    or "http://127.0.0.1:11434")
AI_TIMEOUT = _env_int("MONTAGE_AI_TIMEOUT", 45, 1, 3600)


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

_STYLE_TO_PRESET = {
    "orbit": "orbit_right",
    "push_in": "push_in",
    "pull_out": "pull_back",
    "crane": "high_crane",
}

JANETTO_STYLE_DOC = """\
# 参考スタイル（この説明を「janetto風」として実装する）
- カットは1〜3秒でビートに同期、速いテンポ
- 2.35:1シネマバー。文字・フィルムグレイン・暗いビネット・色収差は使わない
- カメラは2.5度/秒以下のゆっくりした回り込み・寄り、距離フロア950
- キル瞬間: 滑らかなガウス包絡のフラッシュ + ブルーム + 控えめなズームパンチ
  （between()のステップ点滅や定数CAは禁止）
- スキル/スキン: ハイライトのブルーム/VFXグロー + 彩度・コントラスト強調
  + 滑らかなフラッシュ + 制御されたシェイク。文字は出さない
- マルチキル: 2対象を収めるスイープ。キル文字は出さない
- フィナーレ: スロー + 俯瞰 + 最大ズーム + 暖色LUT
- スピードランプ: 移動1.20〜1.35x → キル0.55〜0.65x → 余韻1.0x
  （0.50未満の極端なスローは使わない）
- LUT: warm(金)/greencut(緑橙)/sun(明るい水色)
- 却下済み: キル文字/SKILLSHOT文字、フィルムグレイン、between()点滅、
  定数CA、過剰なshake、mpdecimate、チーズSFX、スマートカット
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


CACHE_VERSION = 3  # fix98: AI camera fields in prompt


def _cache_key(shot_plan):
    if isinstance(shot_plan, dict):
        # Exclude our own previous result: including it made
        # every re-run miss the cache it had just written.
        shot_plan = {k: v for k, v in shot_plan.items()
                     if k != "ai_director"}
    try:
        payload = json.dumps(
            {"cache_version": CACHE_VERSION, "plan": shot_plan},
            sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        # Circular refs / exotic keys: cache simply misses.
        payload = repr((CACHE_VERSION, type(shot_plan)))
    return hashlib.sha256(
        payload.encode("utf-8", "replace")).hexdigest()[:16]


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
    lines = [
        JANETTO_STYLE_DOC, "",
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
        '      "camera_distance_mult": 1.0,',
        '      "camera_yaw_offset_deg": 0,',
        '      "camera_pitch_deg": 45,',
        '      "camera_track_target": "protagonist|victim|midpoint",',
        '      "punch_strength": 0.10,',
        '      "transition_in": "fade|fadeblack|wipeleft",',
        '      "speed_ramp_slow": 0.60,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "bloom_opacity": 0.24,',
        '      "shake": 0.8,',
        '      "flash_brightness": 0.45,',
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
        "- camera_distance_mult: 0.85=寄り、1.0=標準、1.15=引き"
        "（カメラ速度2.5度/秒以下・距離フロア950はルール側で必ず守る）",
        "- 撮影カメラはあなたがショットごとに決める: camera_preset、"
        "camera_yaw_offset_deg（被写体まわりの角度 -30〜30、"
        "正面寄り=0、斜め=±20前後）、camera_pitch_deg（俯角40〜60、"
        "低い迫力=40、俯瞰=55前後）、camera_distance_mult、"
        "camera_track_target（追従対象: protagonist=主人公中心、"
        "victim=被害者中心、midpoint=キル前後は2人の中点）",
        "- 追従対象の目安: 通常キル=midpoint、スキルショットで"
        "主人公の動きが主役=protagonist、被害者の倒れる瞬間を"
        "見せたい=victim、マルチキル=midpoint",
        "- HUDはプログラム側で必ず消すので考慮不要。安全範囲外の"
        "カメラ値はプログラム側でクランプされる",
        "- bloom_opacity: 0.10-0.34（スキル/スキンVFXが光るショットは0.24以上）",
        "- shake: 0.0-1.5（キル時の滑らかな減衰振動。過剰にしない）",
        "- flash_brightness: 0.30-0.55",
        "- skillshot_color: 物理=gold/orange、魔法=violet/cyan、炎=red",
        "- 文字(text)、色収差(rgbashift)、ビネット(vignette)、"
        "フィルムグレイン(grain)は禁止。出力JSONに含めない",
    ]
    return "\n".join(l for l in lines if l)


def _post_ollama(payload, url, timeout):
    if not str(url).lower().startswith(("http://", "https://")):
        raise ValueError(f"invalid Ollama URL: {url!r}")
    req = urllib.request.Request(
        f"{url}/api/generate",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    timeout = max(1.0, min(3600.0, _finite(timeout, AI_TIMEOUT)))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError("ollama response too large")
    body = json.loads(raw)
    if not isinstance(body, dict):
        raise ValueError(f"ollama body not a dict: {type(body)}")
    response = body.get("response", "{}")
    if isinstance(response, dict):
        return response
    if not isinstance(response, str) or not response.strip():
        raise ValueError("ollama response is empty/not text")
    return json.loads(response)


def _ollama_payload(prompt, model):
    """Build the one-shot qwen3:4b request.

    keep_alive=0 makes Ollama unload the model as soon as the response is
    complete.  The GTX 1070 Ti has 8GB, so the director must not stay
    resident while the renderer and then qwen3-vl:4b run.  think=false is
    mandatory for qwen3 models (otherwise the JSON answer can be empty).
    """
    model = str(model or AI_MODEL)
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        "keep_alive": 0,
        # num_ctx: the default 4096 truncates the prompt +
        # per-shot JSON on multi-shot plans, which surfaced
        # as unparseable JSON and a silent rule fallback.
        "options": {"temperature": 0.3, "num_predict": 2048,
                    "num_ctx": 8192},
    }
    if "qwen3" in model.lower():
        payload["think"] = False
    return payload


def _ask_ollama(prompt, model, url, timeout):
    model = str(model or AI_MODEL)
    url = str(url or OLLAMA_URL).rstrip("/")
    payload = _ollama_payload(prompt, model)
    # All local model calls share one lock.  The pipeline is sequential
    # already, but this also protects direct/parallel callers from asking
    # Ollama to load qwen3:4b and qwen3-vl:4b at the same time.
    with MODEL_LOCK:
        try:
            return _post_ollama(payload, url, timeout)
        except urllib.error.HTTPError as e:
            if e.code == 400 and "think" in payload:
                payload.pop("think", None)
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
                max(0.05, min(0.40, bo)), 3)
            applied += 1
        sh = ai.get("shake")
        if _is_number(sh):
            shot["ai_shake"] = round(max(0.0, min(1.5, sh)), 2)
            applied += 1
        fb = ai.get("flash_brightness")
        if _is_number(fb):
            shot["ai_flash_brightness"] = round(
                max(0.30, min(0.55, fb)), 3)
            applied += 1
        if ai.get("reason"):
            reasons = shot.get("ai_reasons")
            if not isinstance(reasons, list):
                reasons = []
                shot["ai_reasons"] = reasons
            reasons.append(str(ai["reason"])[:200])
    # 全ショット quiet の偏りを防ぐ（旧キャッシュ/古いモデル対策の床）。
    quiet_fixed = 0
    known_shots = [s for s in (plan_shots if isinstance(plan_shots, list)
                               else [])
                   if isinstance(s, dict)]
    tiers = [s.get("ai_tier") for s in known_shots if "ai_tier" in s]
    if tiers and all(t == "quiet" for t in tiers):
        known_shots[0]["ai_tier"] = "medium"
        quiet_fixed = 1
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
        cached = _cache_get(key)
        if cached:
            progress(f"  [AI] cache hit (key={key})")
            return _validate_and_apply(shot_plan, cached)
        prompt = _build_prompt(shot_plan)
        progress(f"  [AI] asking {AI_MODEL} at {OLLAMA_URL}...")
        ai_result = _ask_ollama(
            prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
        if not isinstance(ai_result, dict):
            raise ValueError(f"not a dict: {type(ai_result)}")
        ai_shots = ai_result.get("shots")
        n = len(ai_shots) if isinstance(ai_shots, list) else 0
        progress(f"  [AI] response ok ({n} shots, "
                 f"mood={ai_result.get('mood')})")
        _cache_set(key, ai_result)
        return _validate_and_apply(shot_plan, ai_result)
    except Exception as exc:
        progress(f"  [AI] FAILED ({type(exc).__name__}: {exc}), "
                 f"using rules")
        shot_plan["ai_director"] = {
            "enabled": False,
            "model": AI_MODEL,
            "error": f"{type(exc).__name__}: {exc}"[:200],
        }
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