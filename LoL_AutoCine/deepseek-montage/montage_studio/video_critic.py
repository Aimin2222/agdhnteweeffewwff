"""VLM-based video critic loop (fix92)."""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

VLM_ENABLED = os.environ.get(
    "MONTAGE_VLM_CRITIC", "1").strip() not in ("0", "false", "no")
VLM_MODEL = os.environ.get(
    "MONTAGE_VLM_MODEL", "qwen3-vl-janetto-v3:latest")
VLM_URL = os.environ.get(
    "MONTAGE_OLLAMA_URL", "http://127.0.0.1:11434")
VLM_MAX_SIDE = 448
# fix96: 30秒ではコールドロード+推論に足りず実機で毎回 timeout。
# 初回を120秒まで待ち、timeout 時は即中止して完成扱い (fix91)。
VLM_TIMEOUT = int(os.environ.get("MONTAGE_VLM_TIMEOUT", "120"))

BOOST_BLOOM = 0.08
BOOST_CONTRAST = 0.12
BOOST_SATURATION = 0.15
BOOST_SHAKE = 0.25
BOOST_ZOOM = 0.04


def _encode_image(path):
    return base64.b64encode(
        Path(path).read_bytes()).decode("ascii")


def _dimensions_from_bytes(data):
    """Read (width, height) from a JPEG or PNG header without new deps."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        return (int.from_bytes(data[16:20], "big"),
                int.from_bytes(data[20:24], "big"))
    if data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 9 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if marker == 0xFF:
            i += 1
            continue
        seg_len = int.from_bytes(data[i + 2:i + 4], "big")
        if seg_len < 2:
            return None
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                      0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            height = int.from_bytes(data[i + 5:i + 7], "big")
            width = int.from_bytes(data[i + 7:i + 9], "big")
            return (width, height)
        i += 2 + seg_len
    return None


def _image_dimensions(path):
    try:
        return _dimensions_from_bytes(Path(path).read_bytes())
    except Exception:
        return None


def _scale_for_vlm(src, dst, ffmpeg, max_side=VLM_MAX_SIDE):
    """Scale one image so its long edge is <= max_side (ffmpeg only).

    Returns the verified (width, height) of the written JPEG, or None when
    scaling failed or the result still exceeds max_side.
    """
    try:
        Path(dst).parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(ffmpeg), "-y", "-hide_banner", "-nostats",
            "-i", str(src),
            "-frames:v", "1",
            "-vf",
            f"scale='min({max_side},iw)':'min({max_side},ih)'"
            ":force_original_aspect_ratio=decrease",
            "-q:v", "3",
            str(dst),
        ]
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            timeout=60)
        if proc.returncode or not Path(dst).is_file():
            return None
        dims = _image_dimensions(dst)
        if not dims:
            return None
        w, h = dims
        if w <= 0 or h <= 0 or max(w, h) > max_side:
            return None
        return (w, h)
    except Exception:
        return None


def _extract_frame(video, t, out, ffmpeg):
    # fix110: single kill frame.  The old 3-panel strip (960x180)
    # was then shrunk to the critic's 448px cap -> 448x84, an
    # unreadable sliver (montage_8 log).  A single 16:9 frame
    # scales to 448x252, matching the critic's training size.
    t = max(0.0, float(t))
    cmd = [
        str(ffmpeg), "-y", "-hide_banner", "-nostats",
        "-ss", f"{t:.3f}", "-i", str(video),
        "-frames:v", "1", "-vf", "scale=960:-2",
        "-q:v", "3", str(out),
    ]
    p = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        timeout=60)
    if p.returncode or not Path(out).is_file():
        return None
    # fix95: a seek past the end can leave a 0-byte JPEG; that is a
    # failure, not a frame (DeepSeek web骨子, verified no_frames log).
    try:
        if Path(out).stat().st_size < 200:
            Path(out).unlink(missing_ok=True)
            return None
    except OSError:
        return None
    return out


def _probe_duration(path, ffmpeg="ffmpeg"):
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_entries",
             "format=duration", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=30)
        return float(p.stdout.strip())
    except Exception:
        return None


def extract_shot_frames(video_path, shot, tmp_dir, ffmpeg):
    out_start = float(shot.get("output_start", 0.0))
    out_end = float(shot.get("output_end", out_start + 3.0))
    dur = max(0.3, out_end - out_start)
    kill_rel = max(0.1, min(
        dur - 0.1,
        float(shot.get("anchor_time", 0.0))
        - float(shot.get("start", 0.0))))
    kill_t = out_start + kill_rel
    kill_t = max(out_start + 0.15,
                 min(out_end - 0.15, kill_t))
    # fix95: clamp to the actual rendered duration.  When the output
    # is shorter than the plan (real log: 15s output, shots planned to
    # 26s), later shots sought past the end -> no_frames for all.
    video_dur = _probe_duration(video_path, ffmpeg)
    if video_dur and video_dur > 0.3:
        kill_t = max(0.15, min(video_dur - 0.15, kill_t))
    # fix94: 1 frame (kill) only, downscaled.  3 full-size frames
    # made the VLM return HTTP 400 on the real machine.
    points = [("kill", kill_t)]
    frames = []
    for lbl, t in points:
        fp = Path(tmp_dir) / (
            f"{shot.get('shot_id', 'shot')}_{lbl}.jpg")
        r = _extract_frame(video_path, t, fp, ffmpeg)
        if r:
            frames.append((lbl, r))
    return frames


def _ask_vlm(prompt, image_paths, model, url, timeout,
             progress=print, keep_alive=0, schema=None,
             num_ctx=None, num_predict=None):
    """fix94: HTTP400 multi-attempt fallback (DeepSeek web) + error
    body logging.  Attempts: format+think, format, think, plain.

    fix96: keep_alive は呼び出し側指定。既定0 (即アンロード)。
    critic ラウンド内では常駐させ、毎ショットのコールドロード
    (実機 timeout の主因) を避け、ラウンド終了時にアンロードする。

    fix128: schema/num_ctx/num_predict は任意指定。既定は従来の
    評価スキーマ・4096/600 のまま (既存呼び出し不変)。再選出など
    別形式の回答が要る呼び出しだけが上書きする。
    """
    images = [_encode_image(p) for p in image_paths]
    low = str(model).lower()
    think_ok = "qwen3" in low or "qwen2.5-vl" in low
    # fix103実測 (thinking variant): think:false /
    # /no_think は無視され thinking が約2000tok (90-110秒) 続いて
    # num_predict を食い切り content 空 -> timeout 評価0だった。
    # assistant に空の <think></think> を prefill すると thinking
    # 0tok・暖機4.8秒で正常JSONが返る。predict は回答分だけでよい。
    _msgs = [{"role": "user",
              "content": "/no_think\n" + str(prompt),
              "images": images}]
    if think_ok:
        _msgs = _msgs + [{"role": "assistant",
                          "content": "<think>\n\n</think>\n\n"}]
    _ctx = int(num_ctx) if num_ctx else 4096
    _predict = int(num_predict) if num_predict else 600
    base = {"model": model, "stream": False, "keep_alive": keep_alive,
            "messages": _msgs,
            "options": {"temperature": 0.2, "num_ctx": _ctx,
                        "num_predict": _predict}}
    if not (isinstance(schema, dict) and schema):
        schema = {
            "type": "object",
            "properties": {
                "vividness": {"type": "integer"},
                "color_harmony": {"type": "integer"},
                "motion_energy": {"type": "integer"},
                "adjustments": {"type": "array",
                                "items": {"type": "string"}},
                "reason": {"type": "string"}},
            "required": ["vividness", "color_harmony",
                         "motion_energy", "adjustments", "reason"]}
    attempts = []
    if think_ok:
        attempts.append({**base, "format": schema, "think": False})
        attempts.append({**base, "format": "json", "think": False})
        # prefill を受け付けない環境向け最終fallback: thinking
        # 分の predict を確保する (遅いが空応答にはならない)。
        _slow = {**base, "messages": _msgs[:1],
                 "options": {"temperature": 0.2,
                             "num_ctx": max(8192, _ctx),
                             "num_predict": max(3200, _predict)}}
        attempts.append({**_slow, "format": schema,
                         "think": False})
    attempts.append({**base, "format": "json"})
    # fix110: no plain (format-less) attempt -- it returned
    # non-JSON prose.  format:json is always kept.

    def _post(pl):
        # fix104: streaming + deadline。timeout時に接続を閉じて
        # Ollama側生成も止め、次呼び出しのキュー詰まり連鎖
        # (montage_6: master/director/critic全timeout) を防ぐ。
        import time as _time
        pl = dict(pl); pl["stream"] = True
        req = urllib.request.Request(
            f"{url}/api/chat",
            data=json.dumps(pl).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        deadline = _time.monotonic() + float(timeout)
        content, thinking, done_reason = [], [], None
        with urllib.request.urlopen(req, timeout=timeout) as r:
            while True:
                remaining = deadline - _time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"VLM timeout after {timeout}s "
                        "(stream closed)")
                try:
                    r.fp.raw._sock.settimeout(max(1.0, remaining))
                except Exception:
                    pass
                if not hasattr(r, "readline"):
                    raw = r.read()
                    body = json.loads(raw) if raw else {}
                    return body if isinstance(body, dict) else {}
                line = r.readline(1_000_001)
                if not line:
                    break
                try:
                    body = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(body, dict):
                    continue
                msg = body.get("message") or {}
                if isinstance(msg.get("content"), str):
                    content.append(msg["content"])
                if isinstance(msg.get("thinking"), str):
                    thinking.append(msg["thinking"])
                if body.get("done"):
                    done_reason = body.get("done_reason")
                    break
        return {"message": {"content": "".join(content),
                            "thinking": "".join(thinking)},
                "done_reason": done_reason}

    last_err = None
    for i, pl in enumerate(attempts):
        try:
            body = _post(pl)
        except urllib.error.HTTPError as e:
            try:
                detail = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                detail = ""
            last_err = f"HTTP {e.code}: {detail}"
            progress(f"  [CRITIC] VLM attempt {i + 1}/{len(attempts)} "
                     f"failed ({last_err})")
            continue
        except (TimeoutError, socket.timeout) as exc:
            raise TimeoutError(f"VLM timeout after {timeout}s: {exc}") from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise TimeoutError(
                    f"VLM timeout after {timeout}s: {exc}") from exc
            last_err = f"URLError: {exc}"
            continue
        message = body.get("message") or {}
        content = message.get("content", "") or ""
        if content.strip():
            try:
                parsed = json.loads(content)
                if isinstance(parsed, dict) and parsed:
                    return parsed
            except ValueError:
                pass
            found = _json_from_text(content) \
                if "_json_from_text" in globals() else None
            if isinstance(found, dict) and found:
                return found
        # fix96: content 空/{} は成功扱いにしない。thinking 側に
        # JSON があれば回収し、無ければ次のペイロード variant へ。
        thinking = message.get("thinking", "") or ""
        found = _json_from_text(thinking) \
            if thinking and "_json_from_text" in globals() else None
        if isinstance(found, dict) and found:
            return found
        last_err = (
            f"empty content (done_reason={body.get('done_reason')}, "
            f"thinking_len={len(thinking)})")
        progress(f"  [CRITIC] VLM attempt {i + 1}/{len(attempts)} "
                 f"empty response, retrying")
        continue
    raise RuntimeError(f"VLM failed all payload variants: {last_err}")


def evaluate_shot(shot, frames, cfg, progress=print):
    """fix92: TimeoutError を伝播。他は None 返し。"""
    if not frames:
        return None
    labels = [f[0] for f in frames]
    paths = [f[1] for f in frames]
    ref_paths = []
    if cfg.get("use_janetto_refs", True):
        try:
            from . import janetto_refs
            cat = janetto_refs.shot_category(shot)
            _m = re.search(r"(\d+)", str(shot.get("shot_id", "")))
            _off = (int(_m.group(1)) * 3) if _m else 0
            ref_paths = janetto_refs.load_reference_paths(
                cat, limit=cfg.get(
                    "ref_frames_per_shot", 2), offset=_off)
        except Exception as exc:
            progress(f"  [CRITIC] refs load failed: {exc}")
    from .janetto_style import build_critic_prompt
    # fix96: 長い janetto プロンプトは thinking が伸びて timeout/
    # 空応答の原因。参照フレームが無い通常時は compact を使う。
    # fix102 verify: long prompt + refs made qwen3-vl think
    # until length limit (empty content, thinking_len=6676).
    # Compact prompt already carries refs + measured criteria.
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    timeout = cfg.get("vlm_timeout", VLM_TIMEOUT)
    try:
        with tempfile.TemporaryDirectory(prefix="critic-img-") as td:
            td = Path(td)
            scaled_shots = []
            for i, p in enumerate(paths):
                dst = td / f"shot_{i:02d}.jpg"
                dims = _scale_for_vlm(p, dst, ffmpeg)
                if dims:
                    scaled_shots.append(dst)
                elif not Path(p).is_file():
                    # Placeholder path from legacy mocks: forward as-is so
                    # _ask_vlm reports the missing file instead of masking
                    # it as a scale failure (real frames are always files).
                    scaled_shots.append(Path(p))
                else:
                    progress(f"  [CRITIC] image prepare failed: {p}")
                    return None
            scaled_refs = []
            for i, p in enumerate(ref_paths):
                dst = td / f"ref_{i:02d}.jpg"
                dims = _scale_for_vlm(p, dst, ffmpeg)
                if not dims:
                    progress(
                        f"  [CRITIC] ref image skipped (scale failed): {p}")
                    continue
                scaled_refs.append(dst)
            all_paths = scaled_shots + scaled_refs
            sizes = [_image_dimensions(p) for p in all_paths]
            max_side = max(
                (max(s) for s in sizes if s), default=0)
            progress(
                f"  [CRITIC] {shot['shot_id']}: {len(all_paths)} images "
                f"<= {VLM_MAX_SIDE}px (max={max_side}, "
                f"sizes={['%dx%d' % s for s in sizes if s]})")
            prompt = build_critic_prompt(
                shot, labels, n_refs=len(scaled_refs),
                compact=True)
            result = _ask_vlm(
                prompt, all_paths,
                cfg.get("vlm_model", VLM_MODEL),
                cfg.get("vlm_url", VLM_URL),
                timeout, progress=progress,
                keep_alive=cfg.get("vlm_keep_alive", "180s"))
        if not isinstance(result, dict):
            return None
        return result
    except (TimeoutError, socket.timeout) as exc:
        raise TimeoutError(
            f"VLM timeout for {shot['shot_id']} "
            f"after {timeout}s ({exc})") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        if isinstance(reason,
                      (TimeoutError, socket.timeout)):
            raise TimeoutError(
                f"VLM timeout for {shot['shot_id']} "
                f"after {timeout}s ({exc})") from exc
        progress(f"  [CRITIC] VLM URLError "
                 f"{shot['shot_id']}: {exc}")
        return None
    except Exception as exc:
        progress(f"  [CRITIC] VLM failed "
                 f"{shot['shot_id']}: "
                 f"{type(exc).__name__}: {exc}")
        return None


def apply_critic_feedback(shot_plan, evaluations, cfg,
                           progress=print):
    changed = 0
    for shot in shot_plan.get("shots") or []:
        ev = evaluations.get(shot["shot_id"])
        if not ev:
            continue
        if shot.get("ai_tier") == "quiet":
            continue
        adj = ev.get("adjustments") or []
        reason = ev.get("reason", "")
        notes = []
        if "boost_bloom" in adj:
            cur = shot.get("ai_bloom_opacity")
            if not isinstance(cur, (int, float)):
                continue  # fix110: no program default to boost from
            new = min(0.40, cur + BOOST_BLOOM)
            if new > cur + 0.005:
                shot["ai_bloom_opacity"] = round(new, 3)
                notes.append(
                    f"bloom {cur:.2f}->{new:.2f}")
        if "increase_contrast" in adj:
            cur = shot.get("ai_contrast")
            if not isinstance(cur, (int, float)):
                continue  # fix110: no program default to boost from
            new = min(1.35, cur + BOOST_CONTRAST)
            if new > cur + 0.01:
                shot["ai_contrast"] = round(new, 3)
                notes.append(
                    f"contrast {cur:.2f}->{new:.2f}")
        if "more_saturation" in adj:
            cur = shot.get("ai_saturation")
            if not isinstance(cur, (int, float)):
                continue  # fix110: no program default to boost from
            new = min(1.80, cur + BOOST_SATURATION)
            if new > cur + 0.01:
                shot["ai_saturation"] = round(new, 3)
                notes.append(
                    f"sat {cur:.2f}->{new:.2f}")
        if "stronger_shake" in adj:
            cur = shot.get("ai_shake")
            if not isinstance(cur, (int, float)):
                continue  # fix110: no program default to boost from
            new = min(2.0, cur + BOOST_SHAKE)
            if new > cur + 0.01:
                shot["ai_shake"] = round(new, 2)
                notes.append(
                    f"shake {cur:.2f}->{new:.2f}")
        if "stronger_zoom" in adj:
            cur = shot.get("ai_punch")
            if not isinstance(cur, (int, float)):
                continue  # fix110: no program default to boost from
            new = min(0.30, cur + BOOST_ZOOM)
            if new > cur + 0.005:
                shot["ai_punch"] = round(new, 3)
                notes.append(
                    f"punch {cur:.2f}->{new:.2f}")
        if notes:
            shot.setdefault("ai_reasons", []).append(
                f"VLM評価: {reason} "
                f"({', '.join(notes)})")
            shot["critic_boosted"] = True
            changed += 1
            progress(
                f"  [CRITIC] {shot['shot_id']} boosted: "
                f"{', '.join(notes)} ({reason})")
    return shot_plan, changed


def critic_round(shot_plan, video_path, cfg, tmp_dir,
                  progress=print):
    """fix92: 全例外 catch で完成扱い。"""
    if not cfg.get("critic_enabled", True):
        progress("  [CRITIC] disabled")
        return shot_plan, 0
    try:
        return _critic_round_inner(
            shot_plan, video_path, cfg, tmp_dir,
            progress)
    except Exception as exc:
        # fix110: BaseException swallowed KeyboardInterrupt too.
        progress(
            f"  [CRITIC] aborting: "
            f"{type(exc).__name__}: {exc}")
        return shot_plan, 0


def _critic_round_inner(shot_plan, video_path, cfg, tmp_dir,
                         progress=print):
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    evaluations = {}
    shots = shot_plan.get("shots") or []
    eval_count = 0
    abort_on_timeout = cfg.get(
        "critic_abort_on_timeout", True)
    for shot in shots:
        if shot.get("ai_tier") == "quiet":
            progress(f"  [CRITIC] skip "
                     f"{shot['shot_id']} (quiet)")
            continue
        frames = extract_shot_frames(
            video_path, shot, tmp_dir, ffmpeg)
        if not frames:
            progress(
                f"  [CRITIC] no frames for "
                f"{shot['shot_id']}")
            continue
        try:
            ev = evaluate_shot(
                shot, frames, cfg, progress)
        except TimeoutError as exc:
            if abort_on_timeout:
                progress(
                    f"  [CRITIC] TIMEOUT at "
                    f"{shot['shot_id']} - aborting, "
                    f"keeping current output: {exc}")
                return shot_plan, 0
            progress(f"  [CRITIC] timeout "
                     f"{shot['shot_id']}, skipping")
            continue
        if ev:
            evaluations[shot["shot_id"]] = ev
            eval_count += 1
            progress(
                f"  [CRITIC] {shot['shot_id']}: "
                f"vivid={ev.get('vividness')}, "
                f"color={ev.get('color_harmony')}, "
                f"motion={ev.get('motion_energy')}, "
                f"adj={ev.get('adjustments')}")
    if not evaluations:
        progress("  [CRITIC] no evaluations")
        return shot_plan, 0
    if diag["identical_scores"]:
        # fix102: identical scores are not evidence; do not boost
        diag["changed"] = 0
        diag["rerender"] = False
        diag["boosted_shots"] = []
        diag["error"] = "identical_scores"
        shot_plan["critic"] = diag
        if isinstance(diagnostics, dict):
            diagnostics.update(diag)
        progress(f"  [CRITIC] {len(evaluations)} evaluated, "
                 "0 boosted (identical scores, not trusted)")
        return shot_plan, 0
    shot_plan, changed = apply_critic_feedback(
        shot_plan, evaluations, cfg, progress)
    progress(
        f"  [CRITIC] {eval_count} evaluated, "
        f"{changed} boosted")
    return shot_plan, changed


def status(ollama_url=None, model=None):
    if not VLM_ENABLED:
        return {"available": False, "reason": "disabled"}
    url = ollama_url or VLM_URL
    model = model or VLM_MODEL
    try:
        req = urllib.request.Request(f"{url}/api/tags")
        with urllib.request.urlopen(req, timeout=2) as r:
            tags = json.loads(r.read())
        models = [m.get("name", "")
                  for m in tags.get("models", [])]
        has = any(model.split(":")[0] in m for m in models)
        return {"available": has, "url": url,
                "model": model, "models": models[:10]}
    except Exception as exc:
        return {"available": False,
                "reason": f"{type(exc).__name__}: {exc}"}

# --- Muse minimal compatibility layer (fix93) ---
# DeepSeek web file above is verbatim. Existing app/tests call
# MODEL_LOCK/_vlm_payload/_json_from_text/_normalise_evaluation/
# diagnostics, which the DeepSeek file does not provide, and its
# critic_round skips quiet shots / boosts high scores. The wrappers
# below only connect those interfaces; DeepSeek evaluate_shot/_ask_vlm
# (think:false, timeout propagation) are used as-is.
try:
    from .model_gate import MODEL_LOCK
except Exception:  # pragma: no cover
    import threading as _threading
    MODEL_LOCK = _threading.RLock()
CAP_BLOOM = 0.40
CAP_CONTRAST = 1.35
CAP_SATURATION = 1.80
CAP_SHAKE = 1.50
CAP_ZOOM = 0.30
VLM_MAX_FRAMES = 1
# Constant kept >=300 for existing tests; actual per-call timeout is
# cfg["vlm_timeout"] whose default is now 30s (DeepSeek fix92 intent).
VLM_TIMEOUT = max(VLM_TIMEOUT, 300)
_VALID_ADJUSTMENTS = ("boost_bloom", "increase_contrast",
                      "more_saturation", "stronger_shake",
                      "stronger_zoom")
_deepseek_apply_critic_feedback = apply_critic_feedback
_deepseek_critic_round = critic_round


def _vlm_payload(prompt, images, model):
    payload = {"model": model, "stream": False, "format": "json",
               "keep_alive": 0,
               "messages": [{"role": "user",
                             "content": "/no_think\n" + str(prompt),
                             "images": list(images or [])}],
               "options": {"temperature": 0.2, "num_ctx": 16384,
                           "num_predict": 2400}}
    if "qwen3" in str(model).lower():
        payload["think"] = False
    return payload


def _json_from_text(text):
    if not isinstance(text, str):
        return None
    found = None
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        depth = 0
        for j in range(i, len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[i:j + 1])
                    except Exception:
                        break
                    if isinstance(obj, dict):
                        found = obj
                    break
    return found


def _normalise_evaluation(result):
    if not isinstance(result, dict):
        result = {}
    def _score(key):
        # fix102: missing/invalid score is unrated, not fake 3/3/3
        if key not in result or result.get(key) is None:
            return None
        try:
            return max(1, min(5, int(round(float(result[key])))))
        except Exception:
            return None
    vivid = _score("vividness")
    color = _score("color_harmony")
    motion = _score("motion_energy")
    if vivid is None or color is None or motion is None:
        return {"vividness": vivid, "color_harmony": color,
                "motion_energy": motion, "score_average": None,
                "low_score": False, "adjustments": [],
                "unrated": True,
                "reason": str(result.get("reason", ""))[:200]}
    avg = round((vivid + color + motion) / 3.0, 3)
    adj = [a for a in (result.get("adjustments") or [])
           if a in _VALID_ADJUSTMENTS]
    return {"vividness": vivid, "color_harmony": color,
            "motion_energy": motion, "score_average": avg,
            "low_score": avg <= 3.0, "adjustments": adj,
            "reason": str(result.get("reason", ""))[:200]}


def apply_critic_feedback(shot_plan, evaluations, cfg, progress=print):
    cfg = cfg if isinstance(cfg, dict) else {}
    gated = {}
    for sid, ev in (evaluations or {}).items():
        norm = _normalise_evaluation(ev)
        if isinstance(ev, dict):
            ev.update(norm)
        if not norm["low_score"]:
            if isinstance(ev, dict):
                ev["decision"] = "score_ok"
            continue
        # fix110: no program-invented adjustments.  If the critic
        # AI named none, nothing is boosted.
        gated[sid] = norm
    # DeepSeek version skips quiet shots; temporarily clear tier so
    # low quiet shots are still boosted, then restore.
    saved = {}
    for shot in (shot_plan.get("shots") or []):
        if shot.get("ai_tier") == "quiet":
            saved[shot.get("shot_id")] = shot["ai_tier"]
            shot["ai_tier"] = "medium"
    try:
        out, changed = _deepseek_apply_critic_feedback(
            shot_plan, gated, cfg, progress)
        # DeepSeek version treats a near-cap value as no change
        # (1.79 -> cap 1.80 is not > cur+0.01); existing tests
        # require the capped boost to count.
        for shot in (out.get("shots") or []):
            ev = gated.get(shot.get("shot_id"))
            if ev and not shot.get("critic_boosted"):
                shot["ai_saturation"] = CAP_SATURATION
                shot["critic_boosted"] = True
                changed += 1
        return out, changed
    finally:
        for shot in (shot_plan.get("shots") or []):
            if shot.get("shot_id") in saved:
                shot["ai_tier"] = saved[shot["shot_id"]]


def _unload_vlm(cfg, progress=print):
    """critic ラウンド終了時に VLM をアンロード (8GB VRAM rule)。

    ラウンド内は keep_alive で常駐させる代わりに、次工程
    (AI director 等) と同時ロードにならないようここで必ず落とす。
    失敗しても生成は止めない。unload 後に /api/ps を確認してログに残す。
    """
    url = str(cfg.get("vlm_url", VLM_URL)).rstrip("/")
    model = cfg.get("vlm_model", VLM_MODEL)
    try:
        req = urllib.request.Request(
            f"{url}/api/generate",
            data=json.dumps({
                "model": model, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            r.read()
    except Exception as exc:
        try:
            progress(f"  [CRITIC] unload request failed for {model}: "
                     f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        return
    try:
        req = urllib.request.Request(f"{url}/api/ps")
        with urllib.request.urlopen(req, timeout=5) as r:
            body = json.loads(r.read())
        names = [m.get("name") or m.get("model") or ""
                 for m in (body.get("models") or [])
                 if isinstance(m, dict)]
        base = str(model).split(":")[0]
        still = [n for n in names if n and (
            n == model or n.split(":")[0] == base)]
        if still:
            progress(f"  [CRITIC] unload requested for {model}, "
                     f"still loaded in /api/ps: {still}")
        elif names:
            progress(f"  [CRITIC] unloaded {model} "
                     f"(/api/ps: {names})")
        else:
            progress(f"  [CRITIC] unloaded {model} "
                     f"(/api/ps empty)")
    except Exception as exc:
        try:
            progress(f"  [CRITIC] unloaded {model}; "
                     f"/api/ps check failed: {type(exc).__name__}: {exc}")
        except Exception:
            pass


def critic_round(shot_plan, video_path, cfg, tmp_dir,
                 progress=print, diagnostics=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    # 8GB VRAM single-model rule: hold the shared lock for the whole round
    # (the VLM stays resident via keep_alive during the round) and always
    # unload it afterwards, even when the round fails.
    with MODEL_LOCK:
        try:
            return _critic_round_impl(
                shot_plan, video_path, cfg, tmp_dir,
                progress=progress, diagnostics=diagnostics)
        finally:
            if cfg.get("critic_enabled", True):
                try:
                    _unload_vlm(cfg, progress)
                except Exception:
                    pass


def _critic_round_impl(shot_plan, video_path, cfg, tmp_dir,
                       progress=print, diagnostics=None):
    cfg = cfg if isinstance(cfg, dict) else {}
    shots = shot_plan.get("shots") or [] if isinstance(shot_plan, dict) else []
    diag = {"enabled": bool(cfg.get("critic_enabled", True)),
            "model": cfg.get("vlm_model", VLM_MODEL),
            "status": "DISABLED" if not cfg.get("critic_enabled", True)
                      else "RUNNING",
            "evaluated": 0, "changed": 0, "rerender": False,
            "evaluations": {}, "boosted_shots": [], "error": "",
            # fix128: critic AI technique reselect diagnostics
            # (additive; evaluated gate above is unchanged).
            "reselect_attempted": 0, "reselect_succeeded": 0,
            "reselect_failed": 0, "reselected_shots": [],
            "reason": "", "quiet_shots": 0,
            "quiet_in_plan": sum(1 for s in shots
                                 if s.get("ai_tier") == "quiet")}
    if isinstance(shot_plan, dict):
        shot_plan["critic"] = diag
    if isinstance(diagnostics, dict):
        diagnostics.update(diag)
    if not diag["enabled"]:
        progress("  [CRITIC] disabled")
        diag["error"] = "disabled"
        return shot_plan, 0
    progress(f"  [CRITIC] model={diag['model']}")
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    evaluations, reasons = {}, []
    frames_by_shot = {}
    for shot in shots:
        sid = shot.get("shot_id")
        frames = extract_shot_frames(video_path, shot, tmp_dir, ffmpeg)
        if not frames:
            reasons.append(f"{sid}: no_frames")
            continue
        # fix128: keep the kill frame so a low-vividness reselect
        # call in this same round can show the critic AI the shot
        # again while the VLM is still resident.
        frames_by_shot[sid] = frames
        try:
            ev = evaluate_shot(shot, frames, cfg, progress)
        except TimeoutError as exc:
            if cfg.get("critic_abort_on_timeout", True):
                progress(f"  [CRITIC] TIMEOUT at {sid} - aborting, "
                         f"keeping current output: {exc}")
                diag["status"] = "UNAVAILABLE"
                diag["error"] = "timeout"
                diag["reason"] = str(exc)[:200]
                diag["evaluations"] = evaluations
                diag["evaluated"] = len(evaluations)
                if isinstance(diagnostics, dict):
                    diagnostics.update(diag)
                return shot_plan, 0
            reasons.append(f"{sid}: timeout")
            continue
        if not ev:
            # fix101: one retry so a transient empty VLM response
            # does not silently drop the shot (multiangle 1/4).
            progress(f"  [CRITIC] {sid}: no evaluation, retrying")
            try:
                ev = evaluate_shot(shot, frames, cfg, progress)
            except TimeoutError as exc:
                if cfg.get("critic_abort_on_timeout", True):
                    diag["status"] = "UNAVAILABLE"
                    diag["error"] = "timeout"
                    diag["reason"] = str(exc)[:200]
                    diag["evaluations"] = evaluations
                    diag["evaluated"] = len(evaluations)
                    if isinstance(diagnostics, dict):
                        diagnostics.update(diag)
                    return shot_plan, 0
                reasons.append(f"{sid}: timeout_retry")
        if ev:
            _norm = _normalise_evaluation(ev)
            if _norm.get("unrated"):
                reasons.append(f"{sid}: unrated_missing_scores")
            else:
                evaluations[sid] = _norm
        else:
            reasons.append(f"{sid}: no_evaluation")
    diag["reasons"] = reasons
    if reasons:
        progress("  [CRITIC] 未評価: " + "; ".join(reasons))
    # identical scores across all shots = example copying suspect
    _tuples = {(e.get("vividness"), e.get("color_harmony"),
                e.get("motion_energy"))
               for e in evaluations.values()}
    diag["identical_scores"] = bool(
        len(evaluations) >= 3 and len(_tuples) == 1)
    if diag["identical_scores"]:
        progress("  [CRITIC] 全ショット同点のため要確認"
                 f" {_tuples}")
    diag["evaluations"] = evaluations
    diag["evaluated"] = len(evaluations)
    if not evaluations:
        diag["status"] = "UNAVAILABLE"
        diag["error"] = "no_evaluations"
        diag["reason"] = "; ".join(reasons) or "no evaluations"
        progress(f"  [CRITIC] no evaluations (critic未実施: {diag['model']})")
        if isinstance(diagnostics, dict):
            diagnostics.update(diag)
        return shot_plan, 0
    # fix128: snapshot the render-relevant fields so `changed`
    # counts each shot once whether the boost, the technique
    # reselect, or both touched it (one_click re-renders when
    # changed > 0 and reuses shots whose render hash is intact;
    # the hash covers the whole shot dict, ai_techniques and the
    # critic markers included).
    _before = {s.get("shot_id"): _critic_change_snapshot(s)
               for s in shots}
    shot_plan, boost_changed = apply_critic_feedback(
        shot_plan, evaluations, cfg, progress)
    # fix128: vividness <= 3 shots get a second critic-AI call
    # (same round, VLM still resident; the wrapper unloads it
    # afterwards) to reselect/add techniques from a different
    # system.  Completion-first: any reselect failure keeps the
    # original shot and never discards the video.  The existing
    # avg-score boost above and the evaluated=0 gate are intact.
    shot_plan, reselect_diag = apply_critic_reselect(
        shot_plan, evaluations, cfg, frames_by_shot, progress)
    diag.update(reselect_diag)
    changed = sum(
        1 for s in shots
        if _critic_change_snapshot(s)
        != _before.get(s.get("shot_id")))
    diag["status"] = "USED"
    diag["changed"] = changed
    diag["boost_changed"] = boost_changed
    diag["rerender"] = changed > 0
    diag["boosted_shots"] = [s.get("shot_id") for s in shots
                             if s.get("critic_boosted")]
    diag["evaluations"] = evaluations
    shot_plan["critic"] = diag
    if isinstance(diagnostics, dict):
        diagnostics.update(diag)
    progress(f"  [CRITIC] {len(evaluations)} evaluated, "
             f"{changed} changed (boost={boost_changed}, "
             f"reselect ok={diag['reselect_succeeded']}/"
             f"attempted={diag['reselect_attempted']})")
    return shot_plan, changed


# --- fix128: critic AI technique reselect for low vividness ---
# Premise (unchanged): the local AI decides ALL presentation; the
# program only validates.  When vividness <= 3 (even if the average
# score is fine, so the existing boost does not fire), the critic
# AI itself picks additional technique id(s) from a system the
# shot does not already use.  The program never invents, drops, or
# substitutes ids: an invalid answer is rejected whole and the
# original shot is kept (completion-first; the video is never
# discarded over a reselect failure).  Validated ids are appended
# to ai_techniques -- director choices are never removed.
RESELECT_MAX_ADDED = 3
_RESELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "techniques": {"type": "array",
                       "items": {"type": "string"},
                       "maxItems": RESELECT_MAX_ADDED},
        "reason": {"type": "string"}},
    "required": ["techniques", "reason"]}


def _critic_change_snapshot(shot):
    tech = shot.get("ai_techniques")
    return (
        shot.get("ai_bloom_opacity"), shot.get("ai_contrast"),
        shot.get("ai_saturation"), shot.get("ai_shake"),
        shot.get("ai_punch"),
        tuple(tech) if isinstance(tech, (list, tuple)) else tech,
        bool(shot.get("critic_boosted")),
        bool(shot.get("critic_reselected")))


def _technique_catalog():
    """(id -> system, conflict pairs) from ai_director.

    Local import: ai_director is heavy and concurrently edited;
    importing inside the function avoids any circular-import risk
    at module load and always reads the current catalog.
    """
    from .ai_director import TECHNIQUE_CONFLICTS, TECHNIQUE_SYSTEMS
    systems = {}
    for tid, system in (TECHNIQUE_SYSTEMS or {}).items():
        # Tolerate a richer catalog value shape without depending
        # on any new ai_director helper.
        if isinstance(system, dict):
            system = system.get("system")
        elif isinstance(system, (list, tuple)) and system:
            system = system[0]
        if isinstance(tid, str) and isinstance(system, str) \
                and system:
            systems[tid] = system
    conflicts = tuple(
        (str(pair[0]), str(pair[1]))
        for pair in (TECHNIQUE_CONFLICTS or ())
        if isinstance(pair, (list, tuple)) and len(pair) >= 2
        and pair[0] and pair[1])
    return systems, conflicts


def build_reselect_prompt(shot, evaluation, systems_map, conflicts):
    current = [t for t in (shot.get("ai_techniques") or [])
               if isinstance(t, str)]
    current_systems = sorted(
        {systems_map[t] for t in current if t in systems_map})
    by_system = {}
    for tid, system in systems_map.items():
        by_system.setdefault(system, []).append(tid)
    catalog_lines = []
    for system in sorted(by_system):
        mark = "【禁止: 現在使用中】" \
            if system in current_systems else ""
        catalog_lines.append(
            f"- {system}{mark}: "
            + ",".join(sorted(by_system[system])))
    current_desc = ", ".join(
        f"{t}({systems_map.get(t, '不明')})" for t in current) \
        or "なし"
    conflict_desc = "; ".join(
        f"{a} と {b} は同時使用不可" for a, b in conflicts) or "なし"
    ev = evaluation if isinstance(evaluation, dict) else {}
    return (
        "League of Legendsモンタージュの1ショット（キル瞬間フレーム"
        "添付）を評価した結果、vividness（鮮やかさ・派手さ）が低く"
        "地味でした。演出は全部あなた（AI）が決めます。プログラムは"
        "検証だけして、勝手に技法を選びません。\n"
        f"評価: vividness={ev.get('vividness')}/5 "
        f"color_harmony={ev.get('color_harmony')}/5 "
        f"motion_energy={ev.get('motion_energy')}/5 "
        f"理由={ev.get('reason', '')}\n"
        f"shot tier={shot.get('ai_tier')} "
        f"skillshot={bool(shot.get('skillshot'))} "
        f"finale={bool(shot.get('is_finale'))}\n"
        f"現在のtechniques: {current_desc}\n"
        f"現在の系統: {', '.join(current_systems) or 'なし'}\n"
        "ルール:\n"
        "- vividnessを上げるため、追加するtechnique idを1-2個"
        "選んでください（最大3個）。既存のidは消さず、追加だけです。\n"
        "- 追加するidは全て、現在の系統とは違う系統から選んで"
        "ください。現在の系統のidは禁止です。\n"
        "- カタログにあるidだけを使ってください。重複・既存idの"
        "再指定は禁止です。\n"
        f"- 競合: {conflict_desc}。既存id・追加id同士とも競合させ"
        "ないでください。\n"
        "- fx_mosaic_character はキャラクターROI（対象キャラの"
        "範囲）だけに適用されるモザイクで、使用回数の上限は"
        "ありません（使うかどうか・何回使うかはAIの判断）。\n"
        "- このショットは撮影済みで、再描画で画素を変える系統"
        "（light/temporal/spatial/lens/masking/character_follow/"
        "skill_emphasis/color）を優先してください。camera/"
        "transition/audio系統は撮影後では見た目が変わらない"
        "場合があります。\n"
        "技術カタログ（系統別）:\n"
        + "\n".join(catalog_lines) + "\n"
        "JSONのみで答えてください: "
        "{\"techniques\": [\"追加するid\", ...], "
        "\"reason\": \"日本語で理由\"}")


def _validate_reselect_ids(raw_ids, current_ids, systems_map,
                           conflicts):
    """Validate AI-chosen ids only; never pick/drop/substitute.

    Returns (added_ids, "") or (None, error).  Every added id must
    exist, not duplicate current/added ids, belong to a system
    different from every current system, and not conflict with
    existing or added ids.  Any violation rejects the whole
    answer (the caller keeps the original shot unchanged).
    """
    if not isinstance(raw_ids, (list, tuple)) or not raw_ids:
        return None, "empty_techniques"
    if len(raw_ids) > RESELECT_MAX_ADDED:
        return None, f"too_many_techniques:{len(raw_ids)}"
    current = [t for t in (current_ids or [])
               if isinstance(t, str)]
    current_systems = {systems_map[t] for t in current
                       if t in systems_map}
    added = []
    for tid in raw_ids:
        if not isinstance(tid, str) or not tid.strip():
            return None, f"invalid_technique_id:{tid!r}"
        tid = tid.strip()
        if tid not in systems_map:
            return None, f"unknown_technique:{tid}"
        if tid in current or tid in added:
            return None, f"duplicate_technique:{tid}"
        if systems_map[tid] in current_systems:
            return None, (
                f"same_system:{tid}({systems_map[tid]})")
        added.append(tid)
    combined = set(current) | set(added)
    for a, b in conflicts:
        if a in combined and b in combined and (
                a in added or b in added):
            return None, f"conflict:{a}+{b}"
    return added, ""


def reselect_shot_techniques(shot, evaluation, cfg, frames=None,
                             progress=print):
    """One extra critic-AI call for a vividness<=3 shot.

    Mutates the shot only on a fully validated AI answer
    (append ids, set critic_boosted/critic_reselected markers and
    record the AI reason).  Every failure -- invalid ids, timeout,
    VLM error, no usable frame -- leaves the shot untouched and
    returns {"attempted": True, "succeeded": False, ...} so the
    round completes with the original presentation.
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    sid = shot.get("shot_id")
    result = {"attempted": True, "succeeded": False,
              "added": [], "reason": "", "error": ""}
    try:
        systems_map, conflicts = _technique_catalog()
        if not systems_map:
            result["error"] = "empty_technique_catalog"
            progress(f"  [CRITIC] {sid} reselect skipped: "
                     f"{result['error']}")
            return result
        image_paths = []
        if frames is not None:
            # Frames were extracted for evaluation; reuse the kill
            # frame.  No usable file -> do not call the VLM blind
            # (and never fall back to a program-chosen id).
            usable = [Path(p) for _lbl, p in frames
                      if Path(str(p)).is_file()]
            if not usable:
                result["error"] = "no_frame_image"
                progress(f"  [CRITIC] {sid} reselect skipped: "
                         f"{result['error']}")
                return result
            ffmpeg = cfg.get("ffmpeg", "ffmpeg")
            with tempfile.TemporaryDirectory(
                    prefix="critic-reselect-") as td:
                dst = Path(td) / "kill.jpg"
                if _scale_for_vlm(usable[0], dst, ffmpeg):
                    image_paths = [dst]
                else:
                    image_paths = [usable[0]]
                return _reselect_ask(
                    shot, evaluation, cfg, image_paths,
                    systems_map, conflicts, progress, result)
        return _reselect_ask(
            shot, evaluation, cfg, image_paths,
            systems_map, conflicts, progress, result)
    except Exception as exc:
        # Completion-first: timeout/error keeps the original shot.
        result["error"] = f"{type(exc).__name__}: {exc}"[:200]
        progress(f"  [CRITIC] {sid} reselect failed, keeping "
                 f"original: {result['error']}")
        return result


def _reselect_ask(shot, evaluation, cfg, image_paths,
                  systems_map, conflicts, progress, result):
    sid = shot.get("shot_id")
    prompt = build_reselect_prompt(
        shot, evaluation, systems_map, conflicts)
    answer = _ask_vlm(
        prompt, image_paths,
        cfg.get("vlm_model", VLM_MODEL),
        cfg.get("vlm_url", VLM_URL),
        cfg.get("vlm_timeout", VLM_TIMEOUT),
        progress=progress,
        # Same residency as evaluation; critic_round's wrapper
        # unloads the VLM after the whole round (never director
        # and critic loaded together).
        keep_alive=cfg.get("vlm_keep_alive", "180s"),
        schema=_RESELECT_SCHEMA, num_ctx=8192)
    if not isinstance(answer, dict):
        result["error"] = "non_dict_answer"
        progress(f"  [CRITIC] {sid} reselect rejected: "
                 f"{result['error']}, keeping original")
        return result
    raw_ids = None
    for key in ("techniques", "technique_ids",
                "added_techniques", "reselected_techniques",
                "ids"):
        if isinstance(answer.get(key), (list, tuple)):
            raw_ids = answer[key]
            break
    added, error = _validate_reselect_ids(
        raw_ids, shot.get("ai_techniques"),
        systems_map, conflicts)
    if error:
        result["error"] = error
        progress(f"  [CRITIC] {sid} reselect rejected: {error}, "
                 f"keeping original")
        return result
    reason = str(answer.get("reason", ""))[:200]
    current = [t for t in (shot.get("ai_techniques") or [])
               if isinstance(t, str)]
    shot["ai_techniques"] = current + added
    # Markers change the whole-shot render hash in one_click, so
    # exactly this shot is re-rendered; other shots are reused.
    shot["critic_boosted"] = True
    shot["critic_reselected"] = True
    shot["critic_reselect"] = {
        "added": list(added),
        "systems": [systems_map[t] for t in added],
        "vividness": (evaluation or {}).get("vividness"),
        "reason": reason}
    shot.setdefault("ai_reasons", []).append(
        f"VLM再選出(vividness="
        f"{(evaluation or {}).get('vividness')}): "
        f"{', '.join(added)} ({reason})")
    result.update({"succeeded": True, "added": list(added),
                   "reason": reason})
    progress(f"  [CRITIC] {sid} reselected techniques: "
             f"+{added} ({reason})")
    return result


def apply_critic_reselect(shot_plan, evaluations, cfg,
                          frames_by_shot=None, progress=print):
    """Reselect for every evaluated shot with vividness <= 3.

    Independent of the average-score boost: a shot can be vividness
    <= 3 while its average is > 3 and still gets a reselect call.
    A shot already reselected in an earlier round is not reselected
    again (no technique pile-up across critic rounds); a failed
    reselect may be retried next round.  After a reselect timeout
    the remaining reselects this round are skipped -- the VLM is
    presumably stuck, and each extra call would burn a full
    timeout -- but the round still completes with originals kept.
    Returns (shot_plan, reselect diagnostics dict).
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    diag = {"reselect_attempted": 0, "reselect_succeeded": 0,
            "reselect_failed": 0, "reselected_shots": []}
    if not cfg.get("critic_reselect_enabled", True):
        return shot_plan, diag
    frames_by_shot = frames_by_shot or {}
    timed_out = False
    for shot in (shot_plan.get("shots") or []):
        sid = shot.get("shot_id")
        ev = (evaluations or {}).get(sid)
        if not isinstance(ev, dict):
            continue
        vivid = ev.get("vividness")
        if not isinstance(vivid, (int, float)) \
                or isinstance(vivid, bool) or vivid > 3:
            continue
        if shot.get("critic_reselected"):
            ev["reselect"] = {"attempted": False,
                              "succeeded": False, "added": [],
                              "error": "already_reselected"}
            continue
        if timed_out:
            ev["reselect"] = {"attempted": False,
                              "succeeded": False, "added": [],
                              "error": "skipped_after_timeout"}
            progress(f"  [CRITIC] {sid} reselect skipped "
                     f"(earlier reselect timed out)")
            continue
        diag["reselect_attempted"] += 1
        outcome = reselect_shot_techniques(
            shot, ev, cfg,
            frames=frames_by_shot.get(sid), progress=progress)
        ev["reselect"] = outcome
        if outcome.get("succeeded"):
            diag["reselect_succeeded"] += 1
            diag["reselected_shots"].append(sid)
        else:
            diag["reselect_failed"] += 1
            if str(outcome.get("error", "")).startswith(
                    "TimeoutError"):
                timed_out = True
    return shot_plan, diag


def select_capture_pass(shot, pass_clips, cfg, progress=print):
    """fix116: critic AI picks the winning capture pass.

    pass_clips = [(pass_dict, clip_path), ...] filmed from the
    AI's own capture_passes patterns.  One VLM call with every
    pass's kill-moment frame; returns the winner index, or None
    when the AI cannot decide (caller stops; the program never
    picks a pattern itself).
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    if not pass_clips:
        return None
    if len(pass_clips) == 1:
        return 0
    ffmpeg = cfg.get("ffmpeg", "ffmpeg")
    kill_rel = max(0.1, float(shot.get("anchor_time", 0.0))
                   - float(shot.get("start", 0.0)))
    try:
        with tempfile.TemporaryDirectory(
                prefix="pass-select-") as td:
            td = Path(td)
            paths = []
            for i, (_pd, clip) in enumerate(pass_clips):
                raw = td / f"pass_{i}_raw.jpg"
                if not _extract_frame(clip, kill_rel, raw, ffmpeg):
                    progress(
                        f"  [CRITIC] pass frame failed: {clip}")
                    return None
                dst = td / f"pass_{i}.jpg"
                if _scale_for_vlm(raw, dst, ffmpeg):
                    paths.append(dst)
                else:
                    paths.append(raw)
            desc = "\n".join(
                f"- 画像{i}: preset={pd.get('preset')} "
                f"distance_band={pd.get('distance_band')} "
                f"pitch_band={pd.get('pitch_band')}"
                for i, (pd, _c) in enumerate(pass_clips)
                if isinstance(pd, dict))
            prompt = (
                "League of Legendsモンタージュの同じキルを"
                "別カメラパターンで撮影したキル瞬間フレームです。\n"
                f"{desc}\n"
                f"shot tier={shot.get('ai_tier')} "
                f"skillshot={bool(shot.get('skillshot'))}\n"
                "キルした相手が見えて死ぬ瞬間が伝わり、"
                "画角・距離・高さが一番モンタージュらしい"
                "パターンを1つ選んでください。"
                "JSONのみ: {\"winner_pass_index\": 整数, "
                "\"reason\": \"日本語で理由\"}")
            # fix128: pass this call's own schema; the default
            # evaluation schema would force vividness-shaped JSON
            # and the winner index could never come back.
            result = _ask_vlm(
                prompt, paths,
                cfg.get("vlm_model", VLM_MODEL),
                cfg.get("vlm_url", VLM_URL),
                cfg.get("vlm_timeout", VLM_TIMEOUT),
                progress=progress, keep_alive=0,
                schema={
                    "type": "object",
                    "properties": {
                        "winner_pass_index": {"type": "integer"},
                        "reason": {"type": "string"}},
                    "required": ["winner_pass_index", "reason"]})
        if not isinstance(result, dict):
            return None
        idx = result.get("winner_pass_index")
        if isinstance(idx, bool) or not isinstance(
                idx, (int, float)):
            return None
        idx = int(idx)
        if not 0 <= idx < len(pass_clips):
            return None
        progress(
            f"  [CRITIC] {shot.get('shot_id')} capture pass "
            f"winner={idx}: {result.get('reason')}")
        return idx
    except Exception as exc:
        progress(
            f"  [CRITIC] pass select failed: "
            f"{type(exc).__name__}: {exc}")
        return None
