"""再生中リプレイの自動検出（ドロップ不要にするため）。

Replay API (https://127.0.0.1:2999/replay/playback) はリプレイ再生中だけ
応答するが、.rofl のファイル名は返さない。ファイルの特定は
LCU gameflow の gameId と最近の .rofl ファイル名末尾の数字の一致で行い、
取れない場合は最新の .rofl を候補とする（旧アプリ detect_current_replay と
同じ方式）。Qt 非依存・標準ライブラリのみ。
"""
from __future__ import annotations

import base64
import json
import math
import os
import ssl
import urllib.request
from pathlib import Path

REPLAY_API_BASE = "https://127.0.0.1:2999"

_COMMON_LOL_DIRS = (
    r"C:\Riot Games\League of Legends",
    r"D:\Riot Games\League of Legends",
    r"E:\Riot Games\League of Legends",
    r"C:\Program Files\Riot Games\League of Legends",
    r"C:\Program Files (x86)\Riot Games\League of Legends",
)


def _https_json(url, timeout=1.5, headers=None):
    """ローカル自己署名証明書向け GET。プロキシは使わない。失敗時 None。"""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # Riot の自己署名証明書 (ローカルのみ)
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=timeout) as r:
            raw = r.read(1_000_000)
    except Exception:
        return None
    try:
        return json.loads(raw) if raw else None
    except Exception:
        return None


def playback_length(playback):
    """playback 応答から再生中の長さ。再生中でなければ None。

    bool(NaN) は True なので、NaN の length を「再生中」と読まない。
    """
    raw = playback.get("length") if isinstance(playback, dict) else None
    if (isinstance(raw, (int, float)) and not isinstance(raw, bool)
            and math.isfinite(raw) and raw > 0):
        return float(raw)
    return None


def replays_dir():
    return (Path(os.path.expanduser("~")) / "Documents"
            / "League of Legends" / "Replays")


def list_recent_replays():
    d = replays_dir()
    if not d.is_dir():
        return []
    try:
        return sorted(d.glob("*.rofl"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []


def _find_lol_dir():
    cands = []
    env = os.environ.get("LOL_DIR")
    if env:
        cands.append(env)
    try:
        import winreg  # type: ignore
        for hive, sub in (
                (winreg.HKEY_CURRENT_USER,
                 r"Software\Riot Games\League of Legends"),
                (winreg.HKEY_LOCAL_MACHINE,
                 r"SOFTWARE\Riot Games, Inc\League of Legends"),
                (winreg.HKEY_LOCAL_MACHINE,
                 r"SOFTWARE\WOW6432Node\Riot Games, Inc\League of Legends")):
            try:
                with winreg.OpenKey(hive, sub) as k:
                    for name in ("Location", "InstallLocation", "Path"):
                        try:
                            v, _ = winreg.QueryValueEx(k, name)
                            cands.append(str(v))
                        except OSError:
                            pass
            except OSError:
                pass
    except ImportError:
        pass
    cands.extend(_COMMON_LOL_DIRS)
    for c in cands:
        p = Path(c)
        if (p / "Config").is_dir() or (p / "lockfile").exists():
            return p
    return None


def current_game_id(lol_dir=None):
    """LCU gameflow の gameId。取れなければ None。認証情報は返さない。"""
    if lol_dir is None:
        lol_dir = _find_lol_dir()
    if lol_dir is None:
        return None
    try:
        parts = (Path(lol_dir) / "lockfile").read_text(
            encoding="utf-8", errors="ignore").strip().split(":")
        port, password = int(parts[2]), parts[3]
    except Exception:
        return None
    auth = base64.b64encode(f"riot:{password}".encode()).decode()
    session = _https_json(
        f"https://127.0.0.1:{port}/lol-gameflow/v1/session",
        timeout=2.0, headers={"Authorization": f"Basic {auth}"})
    if not isinstance(session, dict):
        return None
    game_data = session.get("gameData")
    if not isinstance(game_data, dict):
        return None
    game_id = game_data.get("gameId")
    if type(game_id) is int and game_id > 0:
        return game_id
    if isinstance(game_id, str) and game_id.isdigit():
        return int(game_id)
    return None


def match_rofl(recent, game_id):
    """(rofl_path, basis) を返す。gameId 一致が無ければ最新を候補に。"""
    recent = [Path(p) for p in recent]
    if game_id:
        for path in recent:
            if path.stem.endswith(str(game_id)):
                return str(path), "lcu_game_id"
    if recent:
        return str(recent[0]), "latest_rofl"
    return None, None


def detect_current_replay(playback=None, recent=None, game_id=None):
    """再生中リプレイを検出する。

    Returns {running, rofl_path, basis, length}。basis は
    "lcu_game_id" / "latest_rofl" / None。引数はテスト注入用で、
    省略時は実 API / 実フォルダを見る。再生中でなければ
    rofl_path は返さない（古い候補を勝手に掴まない）。
    """
    if playback is None:
        playback = _https_json(f"{REPLAY_API_BASE}/replay/playback")
    length = playback_length(playback)
    if length is None:
        return {"running": False, "rofl_path": None,
                "basis": None, "length": None}
    if recent is None:
        recent = list_recent_replays()
    if game_id is None:
        game_id = current_game_id()
    rofl_path, basis = match_rofl(recent, game_id)
    return {"running": True, "rofl_path": rofl_path,
            "basis": basis, "length": length}
