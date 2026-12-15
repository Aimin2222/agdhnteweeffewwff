"""
lolnam実測値ベースのLUTを17x17x17で生成する。
生成先: lut/lolnam_warm.cube, lut/lolnam_greencut.cube, lut/lolnam_sun.cube

実測値（lolnam-full.txt参照）:
- 彩度: 0.85 (warm), 0.80 (greencut), 0.88 (sun)
- R/B比: 1.15 (warm), 1.20 (greencut), 1.18 (sun)
- 黒持ち上げ: 0.05 (全プリセット)
- 四隅ヘイズ: 0.06 (vignette)
"""

import os
import sys
from pathlib import Path

def generate_lut_17x17x17(preset: str) -> str:
    """
    17x17x17のLUTを生成する。
    preset: "warm", "greencut", "sun"
    """
    size = 17
    
    # lolnam実測値ベースのパラメータ
    if preset == "warm":
        saturation = 0.85
        r_boost = 0.05
        b_boost = 0.05
        contrast = 1.067200
        black_lift = 0.05
    elif preset == "greencut":
        saturation = 0.80
        r_boost = 0.06
        b_boost = 0.04
        g_suppress = -0.08
        contrast = 1.05
        black_lift = 0.05
    elif preset == "sun":
        saturation = 0.88
        r_boost = 0.08
        g_boost = 0.03
        contrast = 1.08
        black_lift = 0.08
    else:
        raise ValueError(f"Unknown preset: {preset}")
    
    lines = [
        f'TITLE "montage {preset} grade (lolnam measured)"',
        f"LUT_3D_SIZE {size}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    
    # 17x17x17 = 4913ポイント生成
    for b_idx in range(size):
        for g_idx in range(size):
            for r_idx in range(size):
                # 正規化されたRGB値 (0.0〜1.0)
                r_in = r_idx / (size - 1)
                g_in = g_idx / (size - 1)
                b_in = b_idx / (size - 1)
                
                # 黒持ち上げ
                r = r_in + black_lift * (1 - r_in)
                g = g_in + black_lift * (1 - g_in)
                b = b_in + black_lift * (1 - b_in)
                
                # コントラスト調整
                r = (r - 0.5) * contrast + 0.5
                g = (g - 0.5) * contrast + 0.5
                b = (b - 0.5) * contrast + 0.5
                
                # 彩度調整（YUV変換の簡易版）
                luminance = 0.299 * r + 0.587 * g + 0.114 * b
                r = luminance + (r - luminance) * saturation
                g = luminance + (g - luminance) * saturation
                b = luminance + (b - luminance) * saturation
                
                # カラーバランス（R/G/Bブースト）
                if preset == "warm":
                    r += r_boost
                    b += b_boost
                elif preset == "greencut":
                    r += r_boost
                    g += g_suppress
                    b += b_boost
                elif preset == "sun":
                    r += r_boost
                    g += g_boost
                
                # クランプ
                r = max(0.0, min(1.0, r))
                g = max(0.0, min(1.0, g))
                b = max(0.0, min(1.0, b))
                
                lines.append(f"{r:.6f} {g:.6f} {b:.6f}")
    
    return "\n".join(lines)

def main():
    """lut/ディレクトリに3種のLUTを生成"""
    lut_dir = Path(__file__).parent / "lut"
    lut_dir.mkdir(exist_ok=True)
    
    for preset in ["warm", "greencut", "sun"]:
        lut_path = lut_dir / f"lolnam_{preset}.cube"
        if lut_path.exists():
            print(f"[SKIP] {lut_path} は既に存在します")
            continue
        
        content = generate_lut_17x17x17(preset)
        lut_path.write_text(content, encoding="ascii")
        print(f"[OK] {lut_path} を生成しました（17x17x17 = 4913ポイント）")

if __name__ == "__main__":
    main()