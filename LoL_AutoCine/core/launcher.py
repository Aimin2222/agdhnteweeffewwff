# -*- coding: utf-8 -*-
"""クライアント(LCU)経由で .rofl を再生する。lockfile から自動認証するのでAPIキー入力は不要。

起動順序は LCU → LeagueClient.exe 直接起動 → Windows 関連付け（最終手段）。
関連付けは .rofl に関連付けがない環境で「どのアプリで開きますか」
ダイアログを出すため、直接起動で回避する。失敗した方法の理由は
握りつぶさず、戻り値（起動方法の文字列）や例外メッセージに残す。
"""
from __future__ import annotations
import base64
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

from .paths import league_client_exe, read_lockfile


def _lcu(lol_dir: Path, method: str, path: str, body: Optional[dict] = None):
    lf = read_lockfile(lol_dir)
    if not lf:
        raise RuntimeError("LoLクライアントが起動していません (lockfile が見つかりません)。")
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    auth = base64.b64encode(f"riot:{lf['password']}".encode()).decode()
    req = urllib.request.Request(
        f"https://127.0.0.1:{lf['port']}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Basic {auth}", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ctx))
    try:
        with opener.open(req, timeout=5) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        # LCU のエラー本文（errorCode / message）まで理由に残す。
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
        raise RuntimeError(
            f"LCU が HTTP {e.code} を返しました"
            + (f"：{detail[:300]}" if detail else "")) from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"LCU に接続できませんでした：{e.reason}") from e
    return json.loads(raw) if raw else None


def _game_id_candidates(rofl: Path) -> list[str]:
    """LCU の /lol-replays/v1/rofls/{gameId}/watch に渡す候補。

    gameId は数値の試合ID。ROFL ファイル名は "JP1-616559547" のように
    リージョン接頭辞付きなので、末尾の数字を取り出す。従来はファイル名
    全体を渡しており、LCU が見つけられず失敗していた可能性が高い。
    念のためファイル名全体も候補の最後に残す。
    """
    stem = rofl.stem
    m = re.search(r"(\d+)$", stem)
    out = []
    if m:
        out.append(m.group(1))
    if stem not in out:
        out.append(stem)
    return out


def _watch_via_lcu(lol_dir: Path, rofl: Path) -> None:
    errors = []
    for game_id in _game_id_candidates(rofl):
        path = ("/lol-replays/v1/rofls/"
                f"{urllib.parse.quote(game_id, safe='')}/watch")
        try:
            _lcu(lol_dir, "POST", path, {"componentType": "replay-button"})
            return
        except Exception as e:
            errors.append(f"gameId={game_id}：{e}")
    raise RuntimeError("；".join(errors))


def _watch_via_client_exe(lol_dir: Path, rofl: Path) -> None:
    """LeagueClient.exe に ROFL パスを渡して直接起動する。

    Windows の関連付けを経由しないので、.rofl に関連付けがなくても
    「どのアプリで開きますか」ダイアログは出ない。
    """
    exe = league_client_exe(lol_dir)
    if exe is None:
        raise RuntimeError(
            f"LeagueClient.exe が見つかりません（探した場所：{lol_dir}）")
    kwargs = {"cwd": str(lol_dir)}
    if sys.platform == "win32":
        # 親プロセス（このアプリ）が終了してもクライアントを残す。
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0))
    subprocess.Popen([str(exe), str(rofl)], **kwargs)


def watch_replay(lol_dir: Optional[Path], rofl: Path) -> str:
    """LCU → クライアント直接起動 → 関連付けの順で再生する。

    戻り値は使った方法（"LCU" / "クライアント直接起動" / "関連付け起動"）。
    先の方法が失敗して次の方法で成功した場合は、失敗理由を戻り値に
    添える（呼び出し側がログに出す）。全て失敗したら理由をまとめた
    RuntimeError を出す。
    """
    rofl = Path(rofl)
    if not rofl.exists():
        raise FileNotFoundError(f"リプレイファイルが見つかりません: {rofl}")
    failures = []
    if lol_dir is not None:
        lol_dir = Path(lol_dir)
        try:
            _watch_via_lcu(lol_dir, rofl)
            return "LCU"
        except Exception as e:
            failures.append(f"LCU起動に失敗（{e}）")
        try:
            _watch_via_client_exe(lol_dir, rofl)
            return "クライアント直接起動（" + "／".join(failures) + "）"
        except Exception as e:
            failures.append(f"クライアント直接起動に失敗（{e}）")
    else:
        failures.append("LoLのインストール先が見つかりません")
    if sys.platform == "win32":
        os.startfile(str(rofl))  # type: ignore[attr-defined]
        return ("関連付け起動（" + "／".join(failures)
                + "）。「どのアプリで開きますか」と出たら、"
                  "LeagueClient（LoLクライアント）を選んでください")
    raise RuntimeError(
        "リプレイを起動できませんでした：" + "／".join(failures)
        + "。LoLクライアントを起動してログインしてから、"
          "もう一度お試しください。")


def current_game_id(lol_dir: Optional[Path]):
    """Game id of the session the client is in, via LCU gameflow.

    Returns int or None.  When a replay is playing, the gameflow
    session carries gameData.gameId, which matches the numeric tail
    of the ROFL filename (JP1-<gameId>.rofl).  Any failure (client
    not running, no session, unexpected shape) returns None -- the
    caller falls back to the newest ROFL candidate and lets the
    same-match verification decide.
    """
    if lol_dir is None:
        return None
    try:
        session = _lcu(Path(lol_dir), "GET", "/lol-gameflow/v1/session")
    except Exception:
        return None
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
