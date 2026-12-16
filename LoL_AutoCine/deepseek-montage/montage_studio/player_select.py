"""fix96: 主人公キャラ（10人からプレイヤー）選択。

生成前に10人から1人を選び、そのプレイヤーのキルだけを使う。
選手一覧の取得元（優先順）:
  1. dor.gg フォルダーの TotalEvents.json ``playerList``
     (ORDER/CHAOS: ``name#tag -> champion``) + ChampionKill 件数。
     既定選択は ClipEvents.json basicGameData の録画者本人。
  2. matchDetail.json participantIdentities（チャンピオン名なし）。
  3. 再生中リプレイの Live Client API ``/liveclientdata/playerlist``
     （メインアプリ core/players.py と同じ取得経路）。
PUUID 等の識別子は読んでも保持・表示しない。
"""
from __future__ import annotations

import json
import re
import ssl
import urllib.request
from pathlib import Path

_MAX_JSON = 8 * 1024 * 1024
_LIVE_PLAYERLIST_URL = (
    "https://127.0.0.1:2999/liveclientdata/playerlist")


def normalize_name(name):
    """名前照合用正規化: ``name#tag`` のタグを落とし、空白除去+casefold。

    TotalEvents の KillerName はタグ無し、playerList のキーは
    ``name#tag`` 形式のため、両者を同じ形にして比べる。
    """
    if not isinstance(name, str):
        return ""
    base = name.split("#", 1)[0]
    return re.sub(r"\s+", "", base).casefold()


def _read_json(path):
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size > _MAX_JSON:
            return None
        data = json.loads(p.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _resolve_dor_folder(path):
    """録画入力（フォルダー／中のmp4／親DORフォルダー）から試合フォルダー。"""
    if not path:
        return None
    try:
        p = Path(str(path))
    except (OSError, ValueError, TypeError):
        return None
    folder = p if p.is_dir() else p.parent
    try:
        if not folder.is_dir():
            return None
    except OSError:
        return None
    if (folder / "TotalEvents.json").is_file() or \
            (folder / "matchDetail.json").is_file():
        return folder
    # 親 (E:\\lol\\DOR) を選んだ場合は最新の試合サブフォルダーへ降りる。
    try:
        subs = [s for s in folder.iterdir() if s.is_dir() and (
            (s / "TotalEvents.json").is_file()
            or (s / "matchDetail.json").is_file())]
        subs.sort(key=lambda s: s.stat().st_mtime, reverse=True)
        return subs[0] if subs else None
    except OSError:
        return None


def _kill_counts(total):
    counts = {}
    rows = total.get("totalEvents") if isinstance(total, dict) else None
    if isinstance(rows, list):
        for e in rows:
            if isinstance(e, dict) and e.get("EventName") == "ChampionKill":
                key = normalize_name(e.get("KillerName"))
                if key:
                    counts[key] = counts.get(key, 0) + 1
    return counts


def roster_from_dor_input(path):
    """(players, default_name) を返す。取れなければ ([], None)。

    players: [{name, game_name, champion, team, kills}] ORDER→CHAOS順。
    """
    folder = _resolve_dor_folder(path)
    if folder is None:
        return [], None
    total = _read_json(folder / "TotalEvents.json") or {}
    counts = _kill_counts(total)
    players = []
    roster = total.get("playerList")
    if isinstance(roster, dict):
        for team in ("ORDER", "CHAOS"):
            members = roster.get(team)
            if not isinstance(members, dict):
                continue
            for name, champion in members.items():
                if not isinstance(name, str) or not name.strip():
                    continue
                players.append({
                    "name": name,
                    "game_name": name.split("#", 1)[0],
                    "champion": champion if isinstance(champion, str)
                    else "",
                    "team": team,
                    "kills": counts.get(normalize_name(name), 0),
                })
    if not players:
        md_doc = _read_json(folder / "matchDetail.json") or {}
        md = md_doc.get("matchDetail")
        identities = md.get("participantIdentities") \
            if isinstance(md, dict) else None
        if isinstance(identities, list):
            for entry in identities:
                if not isinstance(entry, dict):
                    continue
                player = entry.get("player")
                if not isinstance(player, dict):
                    continue
                game = player.get("gameName")
                if not isinstance(game, str) or not game.strip():
                    continue
                tag = player.get("tagLine")
                name = f"{game}#{tag}" if isinstance(tag, str) \
                    and tag.strip() else game
                pid = entry.get("participantId")
                team = "ORDER" if isinstance(pid, int) and pid <= 5 \
                    else "CHAOS"
                players.append({
                    "name": name, "game_name": game, "champion": "",
                    "team": team,
                    "kills": counts.get(normalize_name(name), 0),
                })
    default = None
    clip = _read_json(folder / "ClipEvents.json") or {}
    basic = clip.get("basicGameData")
    if isinstance(basic, dict):
        sn = basic.get("summonerName")
        if isinstance(sn, str) and sn.strip():
            key = normalize_name(sn)
            for p in players:
                if normalize_name(p["name"]) == key:
                    default = p["name"]
                    # playerList にチャンピオンが無ければ basic で補う。
                    if not p["champion"] and isinstance(
                            basic.get("champion"), str):
                        p["champion"] = basic["champion"]
                    break
    return players, default


def roster_from_live_client(timeout=2.0):
    """再生中リプレイ／試合の10人。取れなければ []。"""
    try:
        ctx = ssl._create_unverified_context()
        req = urllib.request.Request(_LIVE_PLAYERLIST_URL)
        with urllib.request.urlopen(
                req, timeout=timeout, context=ctx) as r:
            raw = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    players = []
    for p in raw:
        if not isinstance(p, dict):
            continue
        game = p.get("riotIdGameName") or ""
        tag = p.get("riotIdTagLine") or ""
        summ = p.get("summonerName") or p.get("riotId") or ""
        name = p.get("riotId") or (
            f"{game}#{tag}" if game and tag else summ)
        game_name = game or str(summ).split("#", 1)[0]
        if not game_name:
            continue
        players.append({
            "name": str(name or game_name),
            "game_name": str(game_name),
            "champion": str(p.get("championName") or ""),
            "team": p.get("team") if p.get("team") in (
                "ORDER", "CHAOS") else "ORDER",
            "kills": None,
        })
    players.sort(key=lambda x: 0 if x["team"] == "ORDER" else 1)
    return players


def load_roster(recording_path=None, replay_path=None):
    """(players, source, default_name)。DOR優先、無ければ再生中リプレイ。"""
    for candidate in (recording_path, replay_path):
        players, default = roster_from_dor_input(candidate)
        if players:
            return players, "dor", default
    players = roster_from_live_client()
    if players:
        return players, "live_client", None
    return [], None, None


def player_label(player):
    side = "BLUE" if player.get("team") == "ORDER" else "RED"
    champ = player.get("champion") or "?"
    kills = player.get("kills")
    suffix = f"（{kills}キル）" if isinstance(kills, int) else ""
    return f"[{side}] {champ} - {player.get('name', '?')}{suffix}"


def filter_events_for_player(events, selected):
    """選択プレイヤーがキラーのキルだけ残す。

    Returns (filtered_events, kills_before, kills_after)。
    selected が空なら素通し。非キルイベントは保持する。
    """
    events = [e for e in (events or []) if isinstance(e, dict)]
    kills = [e for e in events if e.get("type") == "kill"]
    key = normalize_name(selected)
    if not key:
        return events, len(kills), len(kills)
    # fix104: 主人公のデス時刻を各キルに注記する。montage_6 で
    # キル窓の中に主人公デスが入って「デスシーン」が混入した。
    # デス自体は kept に入れない (既存契約) が、plan_shots が
    # 窓回避/末尾トリムに使えるよう前後最寄りデスまでの秒数を付ける。
    deaths = sorted(
        float(e["time"]) for e in kills
        if normalize_name(e.get("victim")) == key
        and isinstance(e.get("time"), (int, float)))
    kept = []
    after = 0
    for e in events:
        if e.get("type") != "kill":
            kept.append(e)
        elif normalize_name(e.get("killer")) == key:
            e = dict(e)
            t = e.get("time")
            if deaths and isinstance(t, (int, float)):
                before = [d for d in deaths if d < t]
                after_d = [d for d in deaths if d > t]
                if before:
                    e["protagonist_death_before_s"] = round(
                        t - before[-1], 3)
                if after_d:
                    e["protagonist_death_after_s"] = round(
                        after_d[0] - t, 3)
            kept.append(e)
            after += 1
    return kept, len(kills), after
