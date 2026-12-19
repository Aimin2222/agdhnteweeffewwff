"""AI director for montage decisions (fix86)."""
from __future__ import annotations

import hashlib
import json
import os
import urllib.error
import urllib.request
from pathlib import Path

AI_DIRECTOR_ENABLED = os.environ.get(
    "MONTAGE_AI_DIRECTOR", "1").strip() not in ("0", "false", "no")
AI_MODEL = os.environ.get(
    "MONTAGE_AI_MODEL", "qwen3-janetto-text-v2:latest")
OLLAMA_URL = os.environ.get(
    "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434")
AI_TIMEOUT = int(os.environ.get("MONTAGE_AI_TIMEOUT", "45"))

VALID_TIERS = ("quiet", "medium", "hot")
VALID_LUTS = ("warm", "greencut", "sun")
VALID_TRANSITIONS = ("fade", "fadeblack", "wipeleft",
                     "wiperight", "slideleft", "slideright")
VALID_CAMERA_STYLES = ("orbit", "push_in", "pull_out", "crane")
VALID_VIGNETTES = ("PI/6", "PI/5", "PI/4", "PI/3")
VALID_SS_COLORS = ("gold", "violet", "cyan", "orange", "red")

_STYLE_TO_PRESET = {
    "orbit": "orbit_right",
    "push_in": "push_in",
    "pull_out": "pull_back",
    "crane": "high_crane",
}

JANETTO_STYLE_DOC = """\
# 参考スタイル（この説明を「janetto風」として実装する）
- カットは1〜3秒でビートに同期、速いテンポ
- 2.35:1シネマバー、ヴィネット、フィルムグレイン
- カメラは2.5度/秒以下のゆっくりした回り込み・寄り
- キル瞬間: 明るさフラッシュ + 色収差 + ズームパンチ
- スキルショット: 彩度1.5倍 + 金色オーバーレイ + 0.42xスロー
  + 金色「SKILLSHOT」テキスト
- マルチキル: 2対象を収めるスイープ + 「2 KILL」大テキスト
- フィナーレ: スロー + 俯瞰 + 最大ズーム + 暖色LUT
- スピードランプ: 移動1.35x → キル0.5x → 余韻1.0x
- LUT: warm(金)/greencut(緑橙)/sun(明るい水色)
"""


def _cache_dir():
    p = Path.home() / ".cache" / "montage_studio" / "ai_director"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _cache_key(shot_plan):
    payload = json.dumps(shot_plan, sort_keys=True,
                         ensure_ascii=False, default=str)
    payload += f"\nmodel={AI_MODEL}"
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _cache_get(key):
    p = _cache_dir() / f"{key}.json"
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def _cache_set(key, data):
    p = _cache_dir() / f"{key}.json"
    p.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                 encoding="utf-8")


def _summarize_energy(curve, buckets=10):
    if not curve:
        return [0.5] * buckets
    step = max(1, len(curve) // buckets)
    out = []
    for i in range(buckets):
        seg = curve[i * step:(i + 1) * step]
        out.append(round(sum(seg) / max(1, len(seg)), 2))
    return out


def _build_prompt(shot_plan):
    music = shot_plan.get("music") or {}
    shots = shot_plan.get("shots") or []
    energy_summary = _summarize_energy(
        music.get("energy_curve") or [])
    mux_dur = music.get("duration", 30.0)
    mux_rel = (music.get("climax_t", 0) / max(mux_dur, 1e-6))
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
        f"- BPM: {music.get('bpm', 120):.0f}",
        f"- クライマックス時刻: {music.get('climax_t', 0):.1f}秒"
        f" (全{mux_dur:.1f}秒の{mux_rel:.0%})",
        f"- エネルギー曲線(10区間): {energy_summary}",
        "",
        "# ショット一覧",
    ]
    for s in shots:
        lines.append(
            f"- {s['shot_id']}: kill@{s.get('anchor_time', 0):.2f}s, "
            f"skillshot={s.get('skillshot', False)}, "
            f"multi_kill={s.get('multi_kill_count', 1)}, "
            f"finale={s.get('is_finale', False)}, "
            f"duration={s.get('output_end', 0) - s.get('output_start', 0):.1f}s")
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
        '      "punch_strength": 0.10,',
        '      "transition_in": "fade|fadeblack|wipeleft",',
        '      "speed_ramp_slow": 0.55,',
        '      "text": "",',
        '      "rgbashift": 8,',
        '      "vignette": "PI/5",',
        '      "grain": 3,',
        '      "skillshot_color": "gold|violet|cyan|orange|red",',
        '      "bloom_opacity": 0.22,',
        '      "shake": 1.0,',
        '      "flash_brightness": 0.45,',
        '      "reason": "日本語で理由"',
        '    }',
        '  ]',
        "}",
        "",
        "# 判断基準",
        "- opening=quiet寄り、finale=hot必須",
        "- skillshotはlut=sun、punch強め(0.14-0.20)、"
        "camera_preset=close_quarter または push_in",
        "- multi_kill(>=2)はtext='2 KILL'など表示、"
        "camera_preset=orbit_left または orbit_right",
        "- finaleはcamera_preset=high_crane または pull_back",
        "- 静かな区間はspeed_ramp_slow=0.65-0.80、"
        "camera_preset=wide_establish または orbit_right",
        "- クライマックス付近はspeed_ramp_slow=0.40-0.55",
        "- transition_in: finale前はfadeblack、通常はfade",
        "- punch_strengthは0.06-0.22の範囲",
        "- camera_distance_mult: 0.85=寄り、1.0=標準、1.15=引き",
        "- rgbashift: 0=なし、4-12=控えめ、12-20=派手",
        "- vignette: 'PI/5'=標準、'PI/4'=強め、'PI/6'=弱め",
        "- grain: 0=なし、3=標準、5=強め",
        "- bloom_opacity: 0.10-0.30（スキンVFXが光るチャンプは0.25以上）",
        "- shake: 0.0-1.5（キル時の振動。マルチ/フィナーレは1.3以上）",
        "- flash_brightness: 0.30-0.65",
        "- skillshot_color: 物理=gold/orange、魔法=violet/cyan、炎=red",
    ]
    return "\n".join(l for l in lines if l)


def _post_ollama(payload, url, timeout):
    req = urllib.request.Request(
        f"{url}/api/generate",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read())
    return json.loads(body.get("response", "{}"))


def _ask_ollama(prompt, model, url, timeout):
    payload = {
        "model": model,
        "prompt": prompt,
        "stream": False,
        "format": "json",
        # 8GB VRAM: unload the director as soon as the response completes
        # so it never stays resident alongside the VLM critic.
        "keep_alive": 0,
        "options": {"temperature": 0.3, "num_predict": 1500},
    }
    if "qwen3" in model.lower():
        payload["think"] = False
    try:
        return _post_ollama(payload, url, timeout)
    except urllib.error.HTTPError as e:
        if e.code == 400 and "think" in payload:
            payload.pop("think", None)
            return _post_ollama(payload, url, timeout)
        raise


def _validate_and_apply(shot_plan, ai_result):
    try:
        from .camera_presets import CAMERA_PRESETS
        valid_presets = set(CAMERA_PRESETS.keys())
    except ImportError:
        valid_presets = set()
    by_id = {row.get("shot_id"): row
             for row in (ai_result.get("shots") or [])
             if isinstance(row, dict)}
    applied, skipped = 0, 0
    for shot in shot_plan.get("shots") or []:
        ai = by_id.get(shot["shot_id"])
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
        if preset in valid_presets:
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
        if isinstance(cd, (int, float)) and not isinstance(cd, bool):
            shot["ai_camera_distance_mult"] = round(
                max(0.75, min(1.35, cd)), 3)
            applied += 1
        ps = ai.get("punch_strength")
        if isinstance(ps, (int, float)) and not isinstance(ps, bool):
            shot["ai_punch"] = round(max(0.04, min(0.30, ps)), 3)
            applied += 1
        if ai.get("transition_in") in VALID_TRANSITIONS:
            shot["ai_transition"] = ai["transition_in"]
            applied += 1
        slow = ai.get("speed_ramp_slow")
        if isinstance(slow, (int, float)) and not isinstance(slow, bool):
            slow = max(0.35, min(0.85, slow))
            ramp = shot.setdefault("speed_ramp", {})
            segs = ramp.setdefault("segments", [])
            if len(segs) >= 2:
                segs[1]["speed"] = round(slow, 3)
                applied += 1
        txt = ai.get("text")
        if isinstance(txt, str) and txt.strip():
            shot["ai_text"] = txt.strip()[:16]
            applied += 1
        ca = ai.get("rgbashift")
        if isinstance(ca, (int, float)) and not isinstance(ca, bool):
            shot["ai_rgbashift"] = int(max(0, min(20, ca)))
            applied += 1
        vg = ai.get("vignette")
        if vg in VALID_VIGNETTES:
            shot["ai_vignette"] = vg
            applied += 1
        gr = ai.get("grain")
        if isinstance(gr, (int, float)) and not isinstance(gr, bool):
            shot["ai_grain"] = int(max(0, min(8, gr)))
            applied += 1
        sc = ai.get("skillshot_color")
        if sc in VALID_SS_COLORS:
            shot["ai_skillshot_color"] = sc
            applied += 1
        bo = ai.get("bloom_opacity")
        if isinstance(bo, (int, float)) and not isinstance(bo, bool):
            shot["ai_bloom_opacity"] = round(
                max(0.05, min(0.40, bo)), 3)
            applied += 1
        sh = ai.get("shake")
        if isinstance(sh, (int, float)) and not isinstance(sh, bool):
            shot["ai_shake"] = round(max(0.0, min(2.0, sh)), 2)
            applied += 1
        fb = ai.get("flash_brightness")
        if isinstance(fb, (int, float)) and not isinstance(fb, bool):
            shot["ai_flash_brightness"] = round(
                max(0.30, min(0.65, fb)), 3)
            applied += 1
        if ai.get("reason"):
            shot.setdefault("ai_reasons", []).append(
                str(ai["reason"])[:200])
    shot_plan["ai_director"] = {
        "enabled": True,
        "model": AI_MODEL,
        "mood": ai_result.get("mood"),
        "applied_fields": applied,
        "skipped_shots": skipped,
    }
    return shot_plan


def apply_ai_director(shot_plan, cfg, progress=print):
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
    key = _cache_key(shot_plan)
    cached = _cache_get(key)
    if cached:
        progress(f"  [AI] cache hit (key={key})")
        return _validate_and_apply(shot_plan, cached)
    prompt = _build_prompt(shot_plan)
    progress(f"  [AI] asking {AI_MODEL} at {OLLAMA_URL}...")
    try:
        ai_result = _ask_ollama(
            prompt, AI_MODEL, OLLAMA_URL, AI_TIMEOUT)
        if not isinstance(ai_result, dict):
            raise ValueError(f"not a dict: {type(ai_result)}")
        n = len(ai_result.get("shots") or [])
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


def status():
    if not AI_DIRECTOR_ENABLED:
        return {"available": False, "reason": "disabled"}
    try:
        req = urllib.request.Request(f"{OLLAMA_URL}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read())
        models = [m.get("name", "") for m in tags.get("models", [])]
        has_model = any(m.startswith(AI_MODEL.split(":")[0])
                        for m in models)
        return {"available": has_model, "url": OLLAMA_URL,
                "model": AI_MODEL, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}