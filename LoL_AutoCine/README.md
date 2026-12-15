# Montage Studio (lolnam風)

lolnam実測値ベースのLoLリプレイ自動編集ツール。

## 前提条件

1. **Python 3.10以上**
2. **FFmpeg (NVENC対応推奨)**: https://ffmpeg.org/download.html
3. **LoLクライアント**: リプレイAPIが有効になっていること
4. **NVIDIA GPU (推奨)**: NVENCによる高速エンコード

## セットアップ

1. 必要なパッケージをインストール:
   ```bash
   pip install -r requirements.txt
## 使い方（fix71）
1. START_MONTAGE_STUDIO.bat をダブルクリック（初回はLUT生成とFFmpeg/Beat This!準備）
2. GUIで dor.ggフォルダ／リプレイ／音楽を選び、制作開始
3. 録画時の表示モードはフルスクリーン 1920x1080 推奨（外枠なし可、ウィンドウ不可）。録画中は最小化・Alt+Tabしない
4. 色味LUTはシーンで自動選択（キル=warm、通常=greencut）。無効化は MONTAGE_LOLNAM_LUT_AUTO=0
