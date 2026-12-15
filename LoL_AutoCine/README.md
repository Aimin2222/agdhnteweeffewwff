# Montage Studio

League of Legends モンタージュを自動生成するローカルアプリ。

## 必要なもの

- Python 3.11+
- FFmpeg（`ffmpeg` / `ffprobe` が PATH に通っている）
- Ollama（AI演出判断・VLM評価用）
- LUTファイル（`luts/warm.cube`, `luts/greencut.cube`, `luts/sun.cube`）

## セットアップ

```cmd
pip install -r requirements.txt