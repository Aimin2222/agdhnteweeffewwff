"""Bounded, data-only direction; local rule fallback and opt-in Ollama."""
from __future__ import annotations

import http.client
import json
import re
import time

from .planner import PlanError, number

STYLES = ("clean", "cinematic", "impact")
MODELS = ("qwen3-janetto-text-v2:latest", "qwen3:1.7b", "qwen3:4b")

# Effects adopted in v1 (effects-nvenc-shorts-design.md section 3.3):
# the Trial effects that run on plain FFmpeg filters, in Trial
# EFFECT_ORDER (gpu_full.py). Grain and bars are Trial Template-level
# effects; they run last, after the ordered effects (same order as
# Trial build_graph: effects, then grain, then bars).
# fix44 additions (Aimin's effect list, FFmpeg-feasible subset):
# spin_motion / wiggle / film_burn.  Kaleidoscope, mirror, slice,
# block-motion, VHS/glitch stay out: they read as mosaic/noise,
# which Aimin rejected.  Panel/stretch wipes live in the scene
# transition choice (presentation), not as per-shot effects.
ADOPTED_EFFECTS = ("motion_camera", "zoom_blur", "radial_blur", "glitch",
                   "chroma_leak", "flash", "focus_blur", "vignette_fx",
                   "glint", "vr_light_leak", "spin_motion", "wiggle",
                   "film_burn", "grain", "bars")
EFFECT_ORDER = ("motion_camera", "zoom_blur", "radial_blur", "glitch",
                "chroma_leak", "flash", "spin_motion", "film_burn",
                "focus_blur", "vignette_fx", "glint", "vr_light_leak",
                "wiggle")
EFFECT_TAIL = ("grain", "bars")
# Kill-moment effects: gated by enable around the anchor (anchor
# -0.3s to +0.6s, design section 3.3). The rest apply to the whole shot.
KILL_MOMENT_EFFECTS = ("flash", "chroma_leak", "glitch", "zoom_blur", "radial_blur", "spin_motion", "film_burn")
# Trial VIDEO_EFFECT_DEFAULTS for the adopted effects.
EFFECT_DEFAULTS = {"motion_camera": 0.35, "radial_blur": 0.25, "zoom_blur": 0.25,
                   "glitch": 0.0, "chroma_leak": 0.35, "flash": 0.55,
                   "focus_blur": 0.20, "vignette_fx": 0.20, "glint": 0.25,
                   "vr_light_leak": 0.25, "spin_motion": 0.20, "wiggle": 0.15,
                   "film_burn": 0.20, "grain": 0.0,
                   # fix63 janetto letterbox: the renderer draws
                   # ih*0.12*k per bar, so the old 0.06 default
                   # was a 0.7% sliver (invisible).  Measured on
                   # the LTK FINALE reference: ~6% top and
                   # bottom, i.e. k=0.50.  This is the manual
                   # slider default / auto cap only -- auto mode
                   # never emits bars (auto_judgment menu), and
                   # the desktop シネマ強め preset still carries
                   # its own 0.06.
                   "bars": 0.50}
DIRECTION_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"style": {"type": "string", "enum": list(STYLES)},
                   "grade": {"type": "number", "minimum": 0, "maximum": 1},
                   "accent": {"type": "number", "minimum": 0, "maximum": 1}},
    "required": ["style", "grade", "accent"]
}


def _validate_effects(value):
    """Validate the optional "effects" style key: {name: 0..1}.

    Unknown names and out-of-range strengths are PlanError, never
    silently ignored (design section 3.4)."""
    if not isinstance(value, dict):
        raise PlanError("エフェクトは効果名と強さの対応表で指定してください")
    out = {}
    for name, strength in value.items():
        if name not in ADOPTED_EFFECTS:
            raise PlanError(f"未対応のエフェクトです：{name}")
        strength = number(strength, f"エフェクト {name} の強さ")
        if not 0 <= strength <= 1:
            raise PlanError("エフェクトの強さは0〜1")
        out[name] = strength
    return out


def validate_style(value):
    # Optional keys "effects" and "callout" (design section 3.4). The
    # compatibility rule (design section 1.1-3): when "effects" is
    # absent, the returned dict is exactly the old three-key dict --
    # validate_style must NOT inject "effects": {} (that would change
    # _key() and break _load_parent() for old manifests). The same
    # applies to "callout" (default False = absent).
    if (not isinstance(value, dict)
            or not {"style", "grade", "accent"} <= set(value)
            <= {"style", "grade", "accent", "effects", "callout",
                "presentation"}):
        raise PlanError("制作演出の形式が不正です")
    if value["style"] not in STYLES:
        raise PlanError("未対応の演出です")
    grade, accent = (number(value[k], k) for k in ("grade", "accent"))
    if not (0 <= grade <= 1 and 0 <= accent <= 1):
        raise PlanError("演出強度は0〜1")
    if value["style"] == "clean":
        accent = 0.
    result = {"style": value["style"], "grade": grade, "accent": accent}
    if "effects" in value:
        result["effects"] = _validate_effects(value["effects"])
    if "callout" in value:
        if not isinstance(value["callout"], bool):
            raise PlanError("キル表示は true/false で指定してください")
        result["callout"] = value["callout"]
    if "presentation" in value:
        # Auto-mode presentation vocabulary (presentation.py).
        # Absent in manual/old styles, so old hashes are unchanged.
        from .presentation import validate_presentation
        result["presentation"] = validate_presentation(
            value["presentation"])
    return result


def with_effects(style, effects=None, callout=False):
    """Merge user-selected effects into a validated style dict.

    effects=None and callout=False leave the style unchanged: an empty
    effects dict is a no-op (validate_style never injects the "effects"
    key, so an old style hashes identically -- the cache rule). The
    caller decides whether to inherit a parent's effects; this helper
    only merges what it is given.
    """
    merged = dict(validate_style(style))
    if effects:
        merged["effects"] = dict(effects)
    if callout:
        merged["callout"] = True
    return validate_style(merged)


class EffectsState:
    """Headless GUI state for section 07 (effects).

    Pure logic: preset selection, per-effect toggles + strengths, and
    the kill-callout flag. The desktop holds the Tk widgets and
    mirrors this state; the state itself needs no tkinter (GUI tests
    use it directly). Preset names and values come from the desktop's
    EFFECT_PRESETS so this class stays free of display labels.
    """
    CUSTOM = "カスタム"
    # Step 4: effects are judged per shot from the music / kills at
    # plan time (auto_judgment.py).  The stored dict stays empty;
    # callers must pass effects_auto=True instead of effects_dict().
    AUTO = "おまかせ"

    def __init__(self, presets=None):
        self.presets = {k: dict(v) for k, v in (presets or {}).items()}
        # おまかせ is the initial value when the caller offers it
        # (desktop EFFECT_PRESETS); older callers keep 既定.
        self.preset_name = (self.AUTO if self.AUTO in self.presets else
                            "既定" if "既定" in self.presets else "")
        self._effects = dict(self.presets.get(self.preset_name, {}))
        self.callout = False

    @property
    def is_auto(self):
        return self.preset_name == self.AUTO

    def set_preset(self, name):
        if name not in self.presets:
            raise PlanError(f"未対応のエフェクトプリセットです：{name}")
        self.preset_name = name
        self._effects = dict(self.presets[name])

    def set_effect(self, name, on, strength):
        if name not in ADOPTED_EFFECTS:
            raise PlanError(f"未対応のエフェクトです：{name}")
        strength = round(number(strength, f"エフェクト {name} の強さ"), 2)
        if not 0 <= strength <= 1:
            raise PlanError("エフェクトの強さは0〜1")
        if on and strength > 0.001:
            self._effects[name] = strength
        else:
            self._effects.pop(name, None)
        self.preset_name = self._match_preset()

    def _match_preset(self):
        for name, effects in self.presets.items():
            if {k: round(v, 2) for k, v in effects.items()} == self._effects:
                return name
        return self.CUSTOM

    def effects_dict(self):
        return dict(self._effects)


def rules(instruction="", preset="auto"):
    if not isinstance(instruction, str) or len(instruction) > 1200:
        raise PlanError("演出指示は1200文字以内")
    if preset not in ("auto", *STYLES):
        raise PlanError("未対応のプリセット")
    query = instruction.casefold()
    if preset == "auto":
        # Priority: restraint beats aggressive words, including negation cues.
        if any(s in query for s in ("控えめ", "減ら", "なし", "抑え", "シンプル", "エフェクトoff", "less", "clean", "not flashy")):
            preset = "clean"
        elif any(s in query for s in ("派手", "疾走", "激し", "ゴリゴリ", "インパクト", "impact", "dynamic")):
            preset = "impact"
        else:
            preset = "cinematic"
    # fix63 janetto colour emphasis, inside the existing
    # renderer contract: "grade" nudges contrast
    # (1.06+0.04*grade) and "accent" is the triangular
    # brightness pulse on the kill anchor (0.045*accent,
    # +-0.16s, continuous -- no frame step).  Global
    # saturation stays where fix56 measured it (the
    # reference R/B 1.16 / sat median 0.345 is carried by
    # warmth + contrast + skill glow, not a saturation
    # boost, which was the fix50 orange failure).
    return validate_style({"style": preset, "grade": {"clean": .18, "cinematic": .55, "impact": .65}[preset],
                           "accent": {"clean": 0, "cinematic": .45, "impact": .80}[preset]})


def _request(method, path, body=None, timeout=5):
    # Fixed loopback, no HTTP proxy/redirect, no caller endpoint or credentials.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=timeout)
    try:
        conn.request(method, path, body=None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"),
                     headers={"Content-Type": "application/json"} if body is not None else {})
        res = conn.getresponse()
        data = res.read(128*1024+1)
        if res.status != 200 or len(data) > 128*1024:
            raise PlanError("Ollama応答が上限を超えたか失敗しました")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise PlanError("Ollama応答が不正です")
        return value
    finally:
        conn.close()


def _active(request):
    value=request("GET", "/api/ps", timeout=5).get("models")
    if not isinstance(value, list):
        raise PlanError("ローカルモデルの稼働状態を確認できません")
    return value


def choose_direction(instruction="", preset="auto", *, model=None, summary=None, request=None):
    """One local generation maximum; no download, launch, cloud provider or commands.

    If an explicitly requested model may still be loaded, stop the pipeline.
    No prompt receives assets, filesystem paths, player names, or original frames.
    """
    fallback = rules(instruction, preset)
    if preset=="auto" and not instruction.strip() and isinstance(summary,dict):
        interval=summary.get("reference_median_cut_interval")
        bpm=summary.get("bpm")
        if ((isinstance(interval,(int,float)) and 0<interval<1.2) or
            (isinstance(bpm,(int,float)) and bpm>=170 and summary.get("shots",0)>2)):
            fallback=rules("疾走感","auto")
    if model is None or model == "":
        return fallback, {"provider": "RULES", "model_started": False}
    if model not in MODELS:
        raise PlanError("許可されたローカルモデルのみ指定してください")
    request = request or _request
    try:
        entries = request("GET", "/api/tags", timeout=5).get("models")
        if not isinstance(entries, list):
            raise PlanError("モデル一覧が不正")
        matches = [x for x in entries if isinstance(x, dict) and x.get("name")==model and x.get("model")==model]
        row = matches[0] if len(matches)==1 else {}
        details = row.get("details", {})
        if (not isinstance(details,dict) or details.get("format")!="gguf" or
            not isinstance(row.get("size"),int) or not 0 < row["size"] <= 5_000_000_000 or
            not re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", str(row.get("digest","")))):
            return fallback, {"provider":"RULES", "reason":"LOCAL_MODEL_NOT_VERIFIED", "model_started":False}
    except (OSError, ValueError, http.client.HTTPException):
        return fallback, {"provider":"RULES", "reason":"LOCAL_MODEL_UNAVAILABLE", "model_started":False}
    if _active(request):
        raise PlanError("Ollamaに既存の稼働モデルがあります。解放後に実行してください")
    # Summary is constructed from numeric features only by production.
    prompt=("Create one restrained original gameplay montage style. "
            "No camera shake, warping, time changes, code, or URLs. Return the JSON schema only. "
            "User direction: "+instruction+"\nPreset: "+preset+"\nFeatures: "+
            json.dumps(summary or {},ensure_ascii=False,allow_nan=False)+"\nSchema: "+json.dumps(DIRECTION_SCHEMA))
    result = None
    reason = "INVALID_OR_FAILED_LOCAL_PROPOSAL"
    try:
        response = request("POST", "/api/generate", {
            "model":model, "prompt":prompt, "stream":False, "format":DIRECTION_SCHEMA,
            "keep_alive":0, "think":False,
            "options":{"temperature":0.1,"num_predict":192,"num_ctx":2048}}, timeout=120)
        if response.get("done") is True and response.get("model")==model:
            result=validate_style(json.loads(response["response"]))
            if preset!="auto" and result["style"]!=preset:
                result=None
    except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException):
        pass
    # Do not retry generation or evict someone else's model.
    for attempt in range(5):
        if not _active(request):
            break
        if attempt<4:
            time.sleep(.25)
    else:
        raise PlanError("ローカルAIのGPU/RAM解放を確認できません。撮影・書き出しを停止しました")
    info={"provider":"OLLAMA" if result else "RULES", "model":model,
          "model_digest":row["digest"], "generation_requested":True,
          "unloaded_readback":True}
    if result is None:
        info["reason"]=reason
    return result or fallback,info


def shot_style(style, shot):
    """Combo accents vary while cuts, beats and camera paths remain untouched."""
    base=validate_style(style)
    # The plan grade already reflects local music energy. Blend it with the
    # selected style instead of flattening every shot to one intensity.
    energy_grade=number(shot.get("grade",.28),"plan grade")
    base["grade"]=round(max(0.,min(1.,.8*base["grade"]+.2*energy_grade)),4)
    if base["style"] != "clean":
        base["accent"]=round(min(1.,base["accent"]*(.9+.2*energy_grade+.12*max(0,len(shot["events"])-1))),4)
    return base


def revision_range(instruction):
    """Only explicit Japanese/clock intervals; no guessed timestamp or external AI."""
    if not isinstance(instruction,str) or len(instruction)>1200:
        raise PlanError("修正指示は1200文字以内")
    x=instruction.replace("：",":").replace("～","〜")
    first=re.findall(r"最初(?:の)?\s*(\d+(?:\.\d+)?)\s*秒",x)
    token=r"(?:\d{1,3}:\d{2}(?:\.\d+)?|\d+(?:\.\d+)?\s*秒)"
    intervals=re.findall(r"("+token+r")\s*(?:〜|から|–|-)\s*("+token+r")",x)
    def seconds(v):
        if ":" in v:
            mi,sec=v.split(":")
            if float(sec)>=60:raise PlanError("時刻の秒部分が不正")
            return int(mi)*60+float(sec)
        return float(v.replace("秒","").strip())
    if len(first)+len(intervals)>1:raise PlanError("複数の修正範囲は1件ずつ指定してください")
    if first:return 0.,float(first[0])
    if intervals:return tuple(seconds(v) for v in intervals[0])
    points=re.findall(r"(\d{1,3}:\d{2}(?:\.\d+)?)",x)
    if len(points)==1:
        t=seconds(points[0])
        # One frame selects the containing shot; actual changed shot is disclosed.
        return t,t+1/60
    if len(points)>1:raise PlanError("時刻が複数あります。開始・終了を指定してください")
    return None
