"""再生中リプレイの自動検出（ドロップ不要にするため）。

Replay API (https://127.0.0.1:2999/replay/playback) はリプレイ再生中だけ
応答するが、.rofl のファイル名は返さない。ファイルの特定は
LCU gameflow の gameId と最近の .rofl ファイル名末尾の数字の一致で行い、
取れない場合は最新の .rofl を候補とする（旧アプリ detect_current_replay と
同じ方式）。Qt 非依存・標準ライブラリのみ。

このモジュールは定期ポーリングから呼ばれるため、証明書・接続・
lockfile・レジストリ・フォルダーのどれが壊れていても例外を外へ
出さない (失敗は None / 空 / running=False で表す)。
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

# .rofl の直下保存先として追加で見るフォルダー。
# E:\lol の実物は .rofl が直下にあり、サブフォルダー (DOR / montage / pdf 等)
# には .rofl が無い。深い再帰は 3 秒ポーリングを重くし、montage 出力側の
# コピー品を掴む危険もあるため、ここでは直下のみを対象にする。
_EXTRA_REPLAY_DIRS = (
    r"E:\lol",
)

_COMMON_LOL_DIRS = (
    r"C:\Riot Games\League of Legends",
    r"D:\Riot Games\League of Legends",
    r"E:\Riot Games\League of Legends",
    r"C:\Program Files\Riot Games\League of Legends",
    r"C:\Program Files (x86)\Riot Games\League of Legends",
)


def _https_json(url, timeout=1.5, headers=None):
    """ローカル自己署名証明書向け GET。プロキシは使わない。失敗時 None。"""
    try:
        # 証明書ストアが壊れた Windows ではここ自体が失敗しうる。
        ctx = ssl.create_default_context()
        # 順序重要: verify_mode=CERT_NONE の前に check_hostname を切る
        # (逆順は ValueError)。Riot の自己署名証明書 (ローカルのみ)。
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        req = urllib.request.Request(url, headers=headers or {})
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPSHandler(context=ctx))
        with opener.open(req, timeout=timeout) as r:
            # LCU session は環境により大きくなることがあるため
            # 途中で切れて JSON が壊れないよう余裕を持たせる。
            raw = r.read(4_000_000)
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


def _replays_dir_candidates():
    """Replays フォルダーの候補 (通常 / OneDrive / E:\\lol / 環境変数)。

    Windows の「ドキュメント」は OneDrive 配下へ移動されている
    ことが多く、その場合は ~/Documents 側に実体が無い。
    MONTAGE_REPLAY_DIRS は os.pathsep 区切りで追加フォルダーを指定できる
    (相対パス・存在しないパスは安全に無視する)。
    """
    candidates = []
    seen = set()

    def add_path(path):
        try:
            if not path.is_absolute():
                # 環境変数が相対パスだと cwd 次第で別フォルダーを
                # 指すため候補にしない。
                return
            key = os.path.normcase(os.path.normpath(str(path)))
        except (OSError, ValueError):
            return
        if key not in seen:
            seen.add(key)
            candidates.append(path)

    def add(base):
        if not base:
            return
        try:
            add_path(Path(base) / "Documents"
                     / "League of Legends" / "Replays")
        except (OSError, ValueError):
            return

    try:
        add(os.path.expanduser("~"))
    except Exception:
        pass
    add(os.environ.get("USERPROFILE"))
    for var in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        add(os.environ.get(var))
    for extra in _EXTRA_REPLAY_DIRS:
        try:
            add_path(Path(os.path.expandvars(extra)))
        except (OSError, ValueError):
            continue
    try:
        raw = os.environ.get("MONTAGE_REPLAY_DIRS", "")
    except Exception:
        raw = ""
    for part in raw.split(os.pathsep):
        text = part.strip().strip('"').strip()
        if not text:
            continue
        try:
            text = os.path.expandvars(os.path.expanduser(text))
            add_path(Path(text))
        except (OSError, ValueError):
            continue
    return candidates


def replays_dir():
    candidates = _replays_dir_candidates()
    for path in candidates:
        try:
            if path.is_dir():
                return path
        except (OSError, ValueError):
            continue
    if candidates:
        return candidates[0]
    return (Path(os.path.expanduser("~")) / "Documents"
            / "League of Legends" / "Replays")


def list_recent_replays():
    """候補フォルダー全部から .rofl を新しい順に集める。"""
    found = {}
    for directory in _replays_dir_candidates():
        try:
            if not directory.is_dir():
                continue
            entries = list(directory.glob("*.rofl"))
            # 大文字拡張子も拾う。Windows では同じファイルが
            # 両パターンで重複するので下で重複排除する。
            entries.extend(directory.glob("*.ROFL"))
        except (OSError, ValueError):
            continue
        for path in entries:
            try:
                # 1ファイルの stat 失敗 (削除直後・権限) で
                # 全候補を失わない。
                mtime = path.stat().st_mtime
            except (OSError, ValueError):
                continue
            try:
                key = os.path.normcase(
                    os.path.normpath(os.path.abspath(str(path))))
            except (OSError, ValueError):
                continue
            if key not in found or mtime > found[key][0]:
                found[key] = (mtime, path)
    return [path for _mtime, path in
            sorted(found.values(), key=lambda item: item[0],
                   reverse=True)]


def _normalize_lol_candidate(value):
    """レジストリ/環境変数の値をフォルダーパス候補に整える。"""
    if value is None:
        return []
    if isinstance(value, (bytes, bytearray)):
        # レジストリ値が bytes で返る環境でもパスとして読む。
        value = bytes(value).decode("utf-8", "ignore")
    text = str(value).strip().strip('"').strip()
    if not text:
        return []
    try:
        text = os.path.expandvars(text)
        path = Path(text)
        candidates = [path]
        # 実行ファイルのパスや Game/ 等のサブフォルダーを
        # 指している場合は親も候補にする。
        if path.suffix.lower() == ".exe" or path.name.lower() in (
                "game", "config"):
            candidates.append(path.parent)
        return candidates
    except (OSError, ValueError):
        return []


def _find_lol_dir():
    raw_candidates = []
    env = os.environ.get("LOL_DIR")
    if env:
        raw_candidates.append(env)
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
                            raw_candidates.append(v)
                        except OSError:
                            pass
            except OSError:
                pass
    except Exception:
        # 非Windows (ImportError) 以外でも検出全体は止めない。
        pass
    raw_candidates.extend(_COMMON_LOL_DIRS)
    for raw in raw_candidates:
        for path in _normalize_lol_candidate(raw):
            try:
                if (path / "Config").is_dir() \
                        or (path / "lockfile").exists():
                    return path
            except (OSError, ValueError):
                # 埋め込み NUL 等の不正パスで全体を落とさない。
                continue
    return None


def _parse_lockfile(text):
    """lockfile から (port, password) を取る。不正なら None。

    形式は name:pid:port:password:protocol。password に ':' が
    含まれても壊れないよう、両端から切り分ける。
    """
    if not text:
        return None
    parts = text.strip().split(":")
    if len(parts) < 4:
        return None
    try:
        port = int(parts[2].strip())
    except (TypeError, ValueError):
        return None
    if not 1 <= port <= 65535:
        return None
    if len(parts) >= 5:
        password = ":".join(parts[3:-1])
    else:
        password = parts[3]
    password = password.strip()
    if not password:
        return None
    return port, password


def current_game_id(lol_dir=None):
    """LCU gameflow の gameId。取れなければ None。認証情報は返さない。"""
    try:
        if lol_dir is None:
            lol_dir = _find_lol_dir()
        if lol_dir is None:
            return None
        try:
            # lockfile はクライアント使用中で読めないことがある。
            text = (Path(lol_dir) / "lockfile").read_text(
                encoding="utf-8", errors="ignore")
        except Exception:
            return None
        parsed = _parse_lockfile(text)
        if parsed is None:
            return None
        port, password = parsed
        auth = base64.b64encode(
            f"riot:{password}".encode()).decode()
        session = _https_json(
            f"https://127.0.0.1:{port}/lol-gameflow/v1/session",
            timeout=2.0, headers={"Authorization": f"Basic {auth}"})
        if not isinstance(session, dict):
            return None
        game_data = session.get("gameData")
        if not isinstance(game_data, dict):
            return None
        game_id = game_data.get("gameId")
        valid = _valid_game_id(game_id)
        if valid is not None:
            return valid
        if isinstance(game_id, str):
            text_id = game_id.strip()
            # isdigit は全角数字等も通すので ASCII 数字に限る。
            if text_id.isascii() and text_id.isdigit():
                value = int(text_id)
                return value if value > 0 else None
        return None
    except Exception:
        return None


def _valid_game_id(game_id):
    if type(game_id) is int and game_id > 0:
        return game_id
    # JSON の数値が float で来る場合 (123.0) も整数なら受け付ける。
    # bool は type チェックで除外済み。NaN/inf は is_integer で落ちる。
    if (isinstance(game_id, float) and game_id.is_integer()
            and 0 < game_id < 2 ** 63):
        return int(game_id)
    return None


def _path_mtime(path):
    try:
        return path.stat().st_mtime
    except (OSError, ValueError):
        return None


def match_rofl(recent, game_id):
    """(rofl_path, basis) を返す。

    gameId が取れている場合は一致する .rofl だけを返し、無ければ
    (None, "game_id_no_match")。別試合の最新ファイルへは落とさない。
    gameId が取れない場合だけ、全フォルダー統合の最新候補を返す。
    複数フォルダーに同じ gameId があれば更新日時の新しい方を優先する。
    """
    paths = []
    for entry in recent or []:
        if entry is None:
            continue
        try:
            paths.append(Path(entry))
        except (TypeError, ValueError):
            continue
    if paths:
        # 呼び出し側の順序に依存せず、更新日時が新しいものを優先する
        # (stat 不能な合成パスは元の順序を維持する)。
        indexed = list(enumerate(paths))
        indexed.sort(
            key=lambda item: (
                _path_mtime(item[1])
                if _path_mtime(item[1]) is not None else -1.0),
            reverse=True)
        paths = [path for _idx, path in indexed]
    game_id = _valid_game_id(game_id)
    if game_id:
        suffix = str(game_id)
        # まず区切り付き一致 (JP1-<id> 等) を優先し、
        # 無ければ従来どおり末尾一致に落とす。末尾一致だけだと
        # 別試合の ID の末尾と偶然一致することがある。
        for path in paths:
            stem = path.stem
            if stem == suffix or stem.endswith(("-" + suffix,
                                                "_" + suffix)):
                return str(path), "lcu_game_id"
        for path in paths:
            if path.stem.endswith(suffix):
                return str(path), "lcu_game_id"
        return None, "game_id_no_match"
    if paths:
        return str(paths[0]), "latest_rofl"
    return None, None


def detect_current_replay(playback=None, recent=None, game_id=None):
    """再生中リプレイを検出する。

    Returns {running, rofl_path, basis, length}。basis は
    "lcu_game_id" / "latest_rofl" / "game_id_no_match" / None。
    引数はテスト注入用で、省略時は実 API / 実フォルダを見る。
    再生中でなければ rofl_path は返さない（古い候補を勝手に掴まない）。
    """
    if playback is None:
        playback = _https_json(f"{REPLAY_API_BASE}/replay/playback")
    length = playback_length(playback)
    if length is None:
        # fix121: say why, not just "not detected".
        _reason = ("playback_no_response" if playback is None
                   else "playback_bad_length")
        return {"running": False, "rofl_path": None,
                "basis": None, "length": None,
                "reason": _reason, "game_id": None,
                "candidate_count": 0}
    # 再生中であること自体は確定しているので、候補取得や
    # gameId 取得が失敗しても running=True は維持する。
    if recent is None:
        try:
            recent = list_recent_replays()
        except Exception:
            recent = []
    if game_id is None:
        try:
            game_id = current_game_id()
        except Exception:
            game_id = None
    try:
        rofl_path, basis = match_rofl(recent, game_id)
    except Exception:
        rofl_path, basis = None, None
    if basis == "lcu_game_id":
        _reason = "matched"
    elif basis == "game_id_no_match":
        _reason = "game_id_no_match"
    elif basis == "latest_rofl":
        _reason = ("latest_unverified" if game_id is None
                   else "latest_unverified")
    elif not recent:
        _reason = "no_candidates"
    else:
        _reason = "match_failed"
    return {"running": True, "rofl_path": rofl_path,
            "basis": basis, "length": length,
            "reason": _reason, "game_id": game_id,
            "candidate_count": len(recent or [])}
