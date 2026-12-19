# Montage Studio

League of Legends モンタージュを自動生成するローカルアプリ。

## 設計（fix99: AIが全演出を決める）

演出の頭はローカルAI（qwen3-janetto-text-v2:latest）、手足がプログラム。

- **AIが決める**: 音楽の使う区間、使うキルと順番（フィナーレ含む）、
  ショットごとのカメラ（プリセット/角度/俯角/距離/追従対象/寄り引き）、
  エフェクト、色味（LUT/彩度/コントラスト）、スロー・加速、
  スキルショット強調。完成後はVLM（qwen3-vl-janetto-v3:latest）が評価し、
  弱いショットを強めて作り直す。
- **プログラムがやる**: リプレイ撮影、HUD非表示、キャラ追従、
  音ハメ編集、2版出力（replayonly/multiangle）、そしてAIの値を
  安全範囲へクランプすること（カメラ速度2.5度/秒以下、距離フロア950、
  俯角40〜60度、xfade 0.15秒以下、キル文字・フィルムグレイン禁止）。
- UI/CLI の通常生成は AI 必須（`ai_required=True`）。AI が使えないときは
  ルールで完成させず、クリップを作らずエラー停止する（ログに明示）。
  ルールベースの音楽区間/キル選択は、無効化した場合やテスト用の
  フォールバックとしてのみ残る。
- ログ確認: `[AI-MASTER]`（音楽区間・キル順・構成理由）、
  `[CAM-AI]`、`[PLAYER]`、`[CRITIC] evaluated>0`。

## 必要なもの

- Python 3.11+
- FFmpeg（`ffmpeg` / `ffprobe` が PATH に通っている）
- Ollama（AI演出判断・VLM評価用）
- LUTファイル（`luts/warm.cube`, `luts/greencut.cube`, `luts/sun.cube`）

## セットアップ

```cmd
pip install -r requirements.txt