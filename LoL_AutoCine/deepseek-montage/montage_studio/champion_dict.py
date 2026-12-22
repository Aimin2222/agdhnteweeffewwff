"""fix171: champion/skin dictionary as AI material.

Aimin 2026-12-22 23:43 (「1と2もやるよ」 item 1): per-
champion skill character (which of Q/W/E/R is the flashy
skillshot/ult/CC/dash, typical effect prominence) and
skin-theme colour, presented compactly to the director /
critic / effect-peak judgment as material only.  The AI
still decides everything; only the relevant champion/skin
entry for this generation is injected (prompt size, item
B), never the whole dictionary.  Measured effect hue from
the filmed video remains ground truth; this dictionary is
prior knowledge, not a measurement.
"""
from __future__ import annotations

import re

# champion -> compact skill character.  Fields: role,
# flashy (the visually prominent skill), skillshot, cc/dash,
# prominence (high/mid/low typical VFX presence).
CHAMPIONS = {
    "Jinx": "ADC; R=巨大ロケット(画面横断・爆発)が最大の見せ場; W=長射程レーザー; E=罠; dashなし; prominence=high",
    "Kai'Sa": "ADC; R=ダッシュ+シールド突入; W=長射程ミサイル; E=ステルス加速; Q=ミサイル群; prominence=high",
    "Ezreal": "ADC; R=全画面横断の波動が最大; Q=頻繁なミサイル; E=瞬間移動; W=球; prominence=high",
    "Caitlyn": "ADC; R=長射程スナイプ(照準線); Q=貫通弾; E=ネット後退; W=罠; prominence=mid",
    "Ashe": "ADC; R=巨大な氷の矢(全画面・CC)が最大; W=扇状の矢; E=鷹; prominence=high",
    "Varus": "ADC; R=蔓のCC(連鎖); Q=溜め矢; E=矢の雨; prominence=mid",
    "Xayah": "ADC; R=無敵+羽根展開が最大; E=羽根回収(拘束); Q=羽根2枚; W=加速; prominence=high",
    "Aphelios": "ADC; R=月光砲(武器で色変化); 武器ごとに色/形が変わる; prominence=high",
    "Jhin": "ADC; R=4発スナイプ(画面占有・4発目大); W=長射程拘束; E=罠; prominence=high",
    "Miss Fortune": "ADC; R=扇状弾幕が最大; Q=跳弾; E=弾の雨; prominence=high",
    "Lucian": "ADC; R=連射弾幕; E=ダッシュ; Q=貫通光; W=星型; prominence=mid",
    "Samira": "ADC; R=回転弾幕が最大; E=ダッシュ; W=弾消し円; prominence=high",
    "Zeri": "ADC; R=電撃バースト+加速; Q=連射; E=壁越えダッシュ; prominence=high",
    "Kalista": "ADC; E=槍引き抜き(処刑)が決め; R=味方投げ; Q=槍投げ; 跳躍移動; prominence=mid",
    "Draven": "ADC; R=往復する巨大斧が最大; Q=回転斧; W=加速; E=斧押し出し; prominence=high",
    "Tristana": "ADC; R=大砲ノックバック; W=ロケットジャンプ; E=爆弾; prominence=mid",
    "Vayne": "ADC; R=ステルス+強化; E=壁ドンCC; Q=転がり; prominence=mid",
    "Twitch": "ADC; R=貫通連射が最大; Q=ステルス; W=毒瓶; prominence=mid",
    "Kog'Maw": "ADC; R=長射程砲撃(連続); W=射程延長; E=粘液; prominence=mid",
    "Sivir": "ADC; Q=往復ブーメラン; R=全体加速; W=跳弾; prominence=low",
    "Corki": "ADC; R=ミサイル連射; W=炎のダッシュ; Q=爆弾; prominence=mid",
    "Smolder": "ADC; R=巨大な炎の波が最大; Q=火球(進化で変化); E=飛行; prominence=high",
    "Yunara": "ADC; R=強化変身; Q=連射; E=ダッシュ; prominence=mid",
    "Nilah": "ADC; R=引き寄せ回転が最大; E=ダッシュ; W=回避; prominence=high",
    "Yasuo": "MID; R=竜巻追撃の斬撃が最大; Q=竜巻(3段目); E=ダッシュ連打; W=風壁; prominence=high",
    "Yone": "MID; R=大範囲斬撃が最大; Q=突き/竜巻; E=霊体ダッシュ; prominence=high",
    "Ahri": "MID; R=3回ダッシュ; Q=往復する球; E=魅了CC; prominence=high",
    "Akali": "MID; R=2段ダッシュ斬撃; W=煙幕; E=手裏剣; prominence=high",
    "Zed": "MID; R=影分身処刑が最大; Q=手裏剣; W=影ダッシュ; prominence=high",
    "Katarina": "MID; R=回転短剣の嵐が最大; E=瞬間移動; prominence=high",
    "Lux": "MID/SUP; R=極太レーザーが最大; Q=拘束光; E=光の球; prominence=high",
    "Syndra": "MID; R=球の連射が最大; E=球押し出しCC; Q=球生成; prominence=high",
    "Orianna": "MID; R=球中心の引き寄せが最大; Q=球移動; W=加速場; prominence=high",
    "Azir": "MID; R=兵士の壁押し出し; Q=兵士突進; E=ダッシュ; prominence=mid",
    "Viktor": "MID; R=嵐の雲; E=レーザー; W=重力場CC; prominence=mid",
    "LeBlanc": "MID; W=ダッシュ往復; E=鎖CC; R=模倣; prominence=mid",
    "Fizz": "MID; R=巨大サメが最大; E=無敵跳躍; Q=ダッシュ; prominence=high",
    "Lee Sin": "JG; R=蹴り飛ばしが最大; Q=音波ダッシュ; W=味方ダッシュ; prominence=high",
    "Vi": "JG; R=確定突進アッパーが最大; Q=溜めダッシュ; prominence=high",
    "Jarvan IV": "JG; R=地形生成の決闘場が最大; E+Q=旗ダッシュCC; prominence=high",
    "Sejuani": "JG; R=氷の投擲CCが最大; Q=突進; prominence=mid",
    "Kindred": "JG; R=無敵ゾーン; Q=跳躍連射; prominence=mid",
    "Graves": "JG; R=大口径砲; E=ダッシュ; Q=壁爆発; prominence=mid",
    "Thresh": "SUP; Q=フックCCが決め; R=箱の壁; E=押し引き; W=ランタン; prominence=mid",
    "Nautilus": "SUP; R=追尾ノックアップが最大; Q=アンカーCC; prominence=mid",
    "Leona": "SUP; R=太陽光線CCが最大; E=剣ダッシュCC; prominence=mid",
    "Lulu": "SUP; R=巨大化; W=変身CC; Q=ボルト; prominence=low",
    "Renata Glasc": "SUP; R=敵同士を戦わせる波が最大; Q=掴みCC; prominence=high",
    "Karma": "SUP/MID; R強化Q=大爆発; E=シールド加速; prominence=mid",
    "Aatrox": "TOP; R=変身+復活; Q=3段斬撃(中心大); E=ダッシュ; prominence=high",
    "Camille": "TOP; R=決闘檻が最大; E=壁ダッシュCC; prominence=high",
    "Fiora": "TOP; R=急所4つ斬り; Q=突進; W=受け流し; prominence=mid",
    "Jax": "TOP; R=強化; E=回避+スタン; Q=跳躍; prominence=low",
    "Renekton": "TOP; R=巨大化; E=2段ダッシュ; W=スタン; prominence=mid",
    "Gnar": "TOP; R=壁ドン大範囲CCが最大(メガ時); prominence=high",
    "K'Sante": "TOP; R=壁越え決闘が最大; Q=衝撃波; prominence=high",
}

# skin-name keyword -> typical theme colour (prior only;
# measured hue in the video is ground truth).
SKIN_THEMES = (
    ("PROJECT", "シアン/ネオンのSF発光"),
    ("Spirit Blossom", "ピンク/紫の花びら"),
    ("Star Guardian", "パステル+星の輝き"),
    ("Battle Academia", "青/白の学園"),
    ("Pulsefire", "青白い時間エネルギー"),
    ("Dark Star", "紫/黒の宇宙"),
    ("Cosmic", "青紫の星雲"),
    ("Elderwood", "緑/茶の森"),
    ("Coven", "紫/黒の魔女"),
    ("High Noon", "橙/炎の西部"),
    ("True Damage", "紫/金のストリート"),
    ("K/DA", "紫/ピンクのステージ"),
    ("Pool Party", "水色/夏"),
    ("Blood Moon", "赤/黒の月"),
    ("Nightbringer", "赤/黒"),
    ("Dawnbringer", "青/白の光"),
    ("Immortal Journey", "水墨/青緑"),
    ("Faerie Court", "淡いピンク/緑"),
    ("Porcelain", "青白い陶器"),
    ("Mythmaker", "赤/金の祭り"),
    ("Empyrean", "虹色/炎の宇宙"),
    ("Soul Fighter", "橙/紫の格闘"),
    ("Inkshadow", "墨/青の筆跡"),
    ("HEARTSTEEL", "緑/黒のバンド"),
    ("Winterblessed", "白/水色の雪"),
    ("Arcade", "虹色のゲーム"),
    ("Odyssey", "橙/青の宇宙"),
    ("Mecha", "金属/青のロボット"),
    ("Debonair", "白/金の上流"),
    ("Crime City", "紫/緑の裏社会"),
    ("Dragonmancer", "炎/龍"),
    ("Firecracker", "赤/金の花火"),
    ("Lunar", "赤/金の旧正月"),
    ("Bewitching", "橙/紫のハロウィン"),
    ("T1", "赤/白のチームカラー"),
    ("DRX", "青/白のチームカラー"),
    ("EDG", "黒/白のチームカラー"),
    ("FPX", "赤/黒のチームカラー"),
    ("IG", "白/黒のチームカラー"),
    ("SSW", "白/青のチームカラー"),
)



# fix173: live client returns Japanese championName
# (montage_42: アフェリオス), so alias JP -> EN keys.
JP_ALIASES = {
    "ジンクス": "Jinx",
    "カイ＝サ": "Kai'Sa",
    "エズリアル": "Ezreal",
    "ケイトリン": "Caitlyn",
    "アッシュ": "Ashe",
    "ヴァルス": "Varus",
    "ザヤ": "Xayah",
    "アフェリオス": "Aphelios",
    "ジン": "Jhin",
    "ミス・フォーチュン": "Miss Fortune",
    "ルシアン": "Lucian",
    "サミーラ": "Samira",
    "ゼリ": "Zeri",
    "カリスタ": "Kalista",
    "ドレイヴン": "Draven",
    "トリスターナ": "Tristana",
    "ヴェイン": "Vayne",
    "トゥイッチ": "Twitch",
    "コグ＝マウ": "Kog'Maw",
    "シヴィア": "Sivir",
    "コーキ": "Corki",
    "スモルダー": "Smolder",
    "ユナラ": "Yunara",
    "ニーラ": "Nilah",
    "ヤスオ": "Yasuo",
    "ヨネ": "Yone",
    "アーリ": "Ahri",
    "アカリ": "Akali",
    "ゼド": "Zed",
    "カタリナ": "Katarina",
    "ラックス": "Lux",
    "シンドラ": "Syndra",
    "オリアナ": "Orianna",
    "アジール": "Azir",
    "ヴィクター": "Viktor",
    "ルブラン": "LeBlanc",
    "フィズ": "Fizz",
    "リー・シン": "Lee Sin",
    "ヴァイ": "Vi",
    "ジャーヴァンIV": "Jarvan IV",
    "セジュアニ": "Sejuani",
    "キンドレッド": "Kindred",
    "グレイブス": "Graves",
    "スレッシュ": "Thresh",
    "ノーチラス": "Nautilus",
    "レオーナ": "Leona",
    "ルル": "Lulu",
    "レナータ・グラスク": "Renata Glasc",
    "カルマ": "Karma",
    "エイトロックス": "Aatrox",
    "カミール": "Camille",
    "フィオラ": "Fiora",
    "ジャックス": "Jax",
    "レネクトン": "Renekton",
    "ナー": "Gnar",
    "カ・サンテ": "K'Sante",
}


def _norm(name):
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


_NORM_INDEX = {_norm(k): k for k in CHAMPIONS}


def lookup_champion(name):
    """Dictionary entry text for a champion name, or None."""
    name = JP_ALIASES.get(str(name or "").strip(), name)
    key = _NORM_INDEX.get(_norm(name))
    if not key:
        return None
    return CHAMPIONS[key]


def skin_theme(skin_name):
    """Typical theme colour for a skin name, or None."""
    text = str(skin_name or "")
    for keyword, theme in SKIN_THEMES:
        if keyword.lower() in text.lower():
            return theme
    return None


def champion_material_text(champion=None, skin_name=None,
                           skin_id=None):
    """Compact per-generation material line (only the
    relevant entry).  Empty string when nothing is known,
    so prompts stay unchanged in that case."""
    parts = []
    entry = lookup_champion(champion)
    if entry:
        parts.append(f"主人公{champion}: {entry}")
    elif champion:
        parts.append(f"主人公{champion}"
                     "（辞書未収録。測定発光色を材料に）")
    theme = skin_theme(skin_name)
    if skin_name:
        parts.append(
            f"スキン{skin_name}"
            + (f"（テーマ色の目安: {theme}）" if theme
               else ""))
    elif skin_id is not None:
        parts.append(f"skinID={skin_id}"
                     "（名前不明。測定発光色が正）")
    if not parts:
        return ""
    return ("- チャンピオン/スキン材料（判断はAI、無視して"
            "よい。実測発光色が正）: " + "。".join(parts) + "。")
