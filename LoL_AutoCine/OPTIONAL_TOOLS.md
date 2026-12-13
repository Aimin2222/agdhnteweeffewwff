# 任意インストールの編集ツール（fix27）

非商用前提で、調査書（editing-tools-survey.md）のおすすめを導入した。
どれも「入っていれば使う、無ければ従来通り」で、制作を止めない。

| ツール | 役割 | 無い場合 |
|---|---|---|
| Beat This! | ビート＋ダウンビート（小節頭）検出。フィナーレ配置とショット長に使う | 従来の推定（spectral flux） |
| ASS字幕タグ | キル表示を大きくポップ＋スライド＋フェード | drawtext方式、フォント無しは表示省略 |
| FFmpeg xfade | 場面ごとに遷移種を変更（次ショットの前置き部分だけ、キルは隠さない） | concat結合 |
| PySceneDetect | 映像の動き量を演出判断の入力に | 従来のルール判断 |
| Ollama | 演出（強さ・色・遷移・文字サイズ）を構造化JSONで選択、検証して棄却可能 | ルール判断 |

- Beat This! はワンクリック導入（fix47、無料200MB超を承認済み）：
  `START_MONTAGE_STUDIO.bat` 起動時に自動セットアップし、GUIの
  「Beat This!を導入」ボタンでも再試行できる。コマンド入力は不要。
  隔離venv（`tools/bin/beat_this/venv`）にCPU版PyTorch＋torchaudio
  （PyTorch CPUインデックス）と beat-this 一式を入れ、final0モデル
  （約78MB）をダウンロードして動作確認まで行う。推論は別プロセス
  workerで実行し、アプリ本体はtorchを読み込まない。失敗しても
  従来推定で起動・制作できる。GUI上部に「音ハメ：Beat This!／
  従来推定」を常時表示する。アンインストールは
  `tools/bin/beat_this` フォルダの削除のみ。
- その他の任意ツールは手動のみ：
  `pip install -r requirements-optional.txt`
- 無効化：環境変数 `MONTAGE_BEAT_THIS=0`（導入も使用もしない）/
  `MONTAGE_BEAT_THIS_SETUP=0`（起動時の自動導入だけ止める。
  GUIボタンは使える）/ `MONTAGE_PYSCENEDETECT=0`
- Ollama演出選択は既定OFF。有効化は `MONTAGE_OLLAMA_PRESENTATION=1`
  （モデルは `MONTAGE_OLLAMA_MODEL`、既定 qwen3:4b）。制作画面で
  モデルを選んだ場合も、そのモデルで演出選択を試みる。
  接続できない・モデルが無い・JSONが検証を通らない場合は
  ルール判断のまま制作する。送るのは数値特徴だけ（パス・名前・
  画像は送らない）。
- 使われたかどうかは plan の `optional_tools` に記録される。
- Demucs（音源分離）は見送り：PyTorch前提で重く、学習済み重みの
  ライセンスが不明確。ビート／ダウンビートは Beat This! で足りる。
