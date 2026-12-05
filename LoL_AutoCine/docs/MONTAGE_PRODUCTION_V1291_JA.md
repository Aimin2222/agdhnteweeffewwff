# Montage Studio 制作候補版 V1291 — 4〜7工程の結合開発（2026-12-05 JST）

親APP Draft #59 HEAD `df3b5cfbc7796f06015e4ccefd08e4198d692c40`。#57–59の録画制作・試合時計OCR・撮影計画を利用。変更はmontage_studio内、テスト・本書のみ。既存coreのカメラ、LoLプロセス専用録音、UI3、管理側通常5部門、Windows Task、ReleaseやIssueを変えない。

**現在は候補版であり、LoL実機での正式受入ではない。** 大容量素材、Ollama実モデル、Windows/LoL/ROFL/WGC/Native Audio Helper/NVENC実機、実GUI外観、芸術的品質/独立専門レビューは未検証。通常5部門のOffice再起動QAは別工程で延期。

## 4. リプレイ撮影・合成

- 同一ROFLと録画の本人確認、他のカメラアプリ停止を今回ごとに確認。対応パッチで既に開かれたリプレイ（1x/一時停止・俯瞰対象固定）を使用。ROFL自動起動やクライアント設定変更は行わない。
- イベントJSONがない場合は既存scan_killsを使って完全スキャン結果を新規制作履歴へ保存できる（scope=scanなら撮影せず録画編集）。実機撮影する場合は計画／分析後に全ChampionKillのID、時刻、参加者と長さを再照合。生成した元JSONは同一性の独立証明ではなく本人確認由来。既存完全スキャンJSONがあれば初回取得を繰り返さない。対象10人から1名が一意、サイド別の事前目視QA承認があるものだけ撮影。承認台帳をコードで捏造しない。
- `live_capture.py` は既存 `ReplayAPI` / `WGCWindowSource` / `record_one_clip` / `PreferredGameAudio` に接続。撮影はfirst（1ショット）/all（全候補）/changed（部分変更）から明示選択。third + fixed_autoの等速・TargetLock・場面キー、現行HUD保持。実機計測としてclip時間/フレーム数（要求〜+6frames）、60fps、rigのfps/thirdかつfallbackなし、cam_errors=0、既存イベント観測誤差≤0.10秒、LoL専用WAVの長さを判定。不足・キャンセル・同一性の矛盾はHOLD。目視可視性は判定していない。
- 撮影後はsource停止、ReplayAPIの開始時刻・元俯瞰固定カメラを復元しGET照合。失敗はHOLD。既存ルート内の録画・音声副作用を新規に模倣しない。単独Studio相互のatomic lockはあるが、別の旧AutoCineアプリのロックと共有していないので本人による停止確認が必要。
- `production_render.py` は同じ出力フレーム上に実プレイと3D撮影を切替合成。イベント前17フレーム/後20フレームは元の実プレイ画を保つ。12フレーム以上の安全な隙間だけ3D画に切替。録画側の音声＋連続BGMを使うので3D撮影切替時もゲーム音を途切れさせない。別途生成するLoL専用WAVは撮影の証拠として保持し、合成音声には追加しない。元録画の音声がLoLだけか/実キル音が聞こえるかは本人確認が必要。実撮影済みのゲーム映像を用いたQAはまだ成立していない。

## 5. 高度演出の初期機能・ローカルAI

`direction.py`: 完全自動/指示付きの同じ型付き演出設定。日本語の「疾走感」「派手」「控えめ」「減らす」等を限定キーワード方式で解釈。cutテンポの粗い参照特徴・楽曲BPM・各場面の既存energy由来grade・イベント群を反映する。素材自体や参考作品を複製しない。

- clean / cinematic / impact：色調・軽いシャープネス、単発の柔らかい光量パルス、短い2フレーム混合残像。音ハメ時刻・尺を変えず、シェイク/強制ワープ/過剰な目まぐるしい効果なし。正確なスキル軌道の発光、物体の2.5D切抜やマスク、パーティクル、真の3D生成、背景破壊は未実装。影響を受けない実プレイを優先。
- 任意Ollama（すでに導入済み、起動済みの qwen3:1.7b / qwen3:4b のみ）：127.0.0.1:11434固定、tagsにローカルgguf相当とサイズ/ハッシュのメタ情報、既存稼働モデルなしを確認。JSONスキーマ付きで1回だけ生成、厳密に3個の列挙/数値パラメータを検査。コマンド/パス/任意フィルターを実行しない。素材、ローカルパス、プレイヤー名を送信しない。生成後keep_alive=0と/api/psの空を確認、解放未確認ならHOLD。事前未導入や応答不適合では条件を満たせばルール経路に戻る。自動起動・pull・クラウドAPI呼び出しなし。ローカルサーバ設定自体の外部通信監査はしていない。実モデル未評価。現PCでの負荷を抑えるためLoL撮影・スキャンとの同一ジョブ併用を拒否。
- FFmpeg＋既存NumPy、Tesseractの既存同期経路を使用。新依存をインストールしない。V1281で評価したOpenCV/librosa、MLT/Kdenlive、ComfyUI/SAM、Blenderはバージョン・パスカル/VRAM互換性や品質を実機で比較してから拡張。これらの導入や機能を今回完了したとは扱わない。現状既存NumPyの音楽推定・FFmpegのCPUレンダリングで制作可能（ビート/曲区間の意味的正解や全曲尺出力は保証しない）。自動制作はイベントで成立した尺で、楽曲はその区間を連続使用。

## 6. 部分修正・品質検査

`production.py`: 同一フォルダに新規MP4と同名 `.autocine` フォルダ。素材のSHA256/バイト数を開始と完了で照合、ツールfingerprint、編集計画、素材参照、個別ショットMOV、capture/WAV、演出・QA、親manifestのSHA。録画・楽曲・参考・旧成果は上書きしない。モデル/実機の承認フラグを履歴に再利用可能な認可として保存しない。

- 部分修正は入力範囲と交差するショットだけを再編集。日本語「最初の30秒」「0:10〜0:20」「1:20」の明示時刻を解釈（単一時刻はその時刻を含むショット）。未変更ショットの依存hashと旧バイトを照合して別ファイルへコピーし、再エンコードせず再利用する。画の再エンコードは変更ショットだけ。最終連結・BGM/ゲーム音AACは全体を再合成するため旧MP4全体や音声がbyte-identicalではない。旧出力と旧履歴に変更があればHOLD。
- カメラを変える修正に今回の実機再撮影許可が必須。過去に撮影済みでも許可を継承しない。演出だけの修正は撮影素材も再利用できる。指示履歴はローカルに保存し、実際の学習/ファインチューニングではない。
- ショット単位でH.264 / 1920×1080 / 60FPS / PCM stereo / 音声・映像尺 / デコード・持続黒画を検査。持続静止画候補は警告、意図的な静止との区別は目視。効果処理失敗のみ最大1回plainへ戻して再試験（撮影・モデル・タスクの自動再試行なし）。最終は既存verify_outputの全デコード/フレーム数/音声ヘッドルーム/無音等を通過した場合だけcreate-onlyで出力。失敗原因を新規hold.jsonに残す。
- 同一ローカルNTFSディレクトリのハードリンクで新規MP4を確定。候補MP4は履歴内にもリンクとして残る（同一データ、追加容量を二重に持つものではない）。その後に別のデータ書込みはしない。未確定履歴は再利用不可。音源/動画/manifestはユーザーPCにのみ残す。Gitへ送信しない。
- GUIは素材登録・設定・制作開始・停止予約・部分修正・QA保存。Tk操作をメインスレッドに限定。停止は処理中FFmpegの安全境界か撮影停止時（最大処理timeout）、即時プロセス強制終了ではない。既存録画プレビューCLIはそのまま利用可。

## 7. 総合QA/Windows試験の入口

ローカル環境 Python 3.12.16, NumPy 2.3.5, FFmpeg 7.1.5, Tesseract 5.5.0、既存依存のみ。QAでは録画/BGM/ROFLダミー素材を使う。fake ReplayAPI/recorderを注入し、実FFmpegの画像と音声を生成、実3D撮影ではない。最初のFFmpeg出力試験で `-frames:v` が音声と最終durationを短縮したためCFR + trim + -tに修正、90frames/1.5s/60FPS/音声1.5sをreadback。**最終55/55 PASS（新規15＋既存40、SKIPなし、93.775秒）**。実MP4生成、合成カメラ映像とのハイブリッド、イベント保護領域の画差比較、部分修正の変更外ショットSHA一致、原本・旧MP4/manifest SHA不変、連続BGM＋ゲーム音の周波数確認、fake replay scan/capture/復元、同一性不一致停止、ルール/Ollama型契約、排他・修正範囲、演出失敗の1回修正/HOLD、実OCRを含む。

```
python -m compileall -q montage_studio tests/test_montage_production.py
python -m unittest discover -s tests -p "test_montage_*.py" -v
```

Windows本人試験は**後日**、旧アプリ別作業フォルダと固定GitHub HEADで、既存Python/FFmpeg/ffprobe、必要に応じてTesseract、Native Audio Helperの存在を確認。何も自動導入しない。まず合成fixture QA、その後本人の実録画+楽曲（録画のみ）、次に対応リプレイのイベント自動取得。安全な対象固定・BLUE/REDのthirdの目視QAが成立した側だけfirstを試し、対象・キル瞬間・音ハメ・復元・GPU/速度/画質を本人確認。firstが未検証ならallを無理に進めない。部分修正と旧ファイル保全も実素材で確認。録画/素材をGitに添付しない。再起動不要、管理側Officeの再起動検証とは別。

GUI:
```
python -m montage_studio --gui
```

録画のみCLI（既存 project.json と新規MP4を指定）:
```
python -m montage_studio --produce --project project.json --output montage.mp4 --instruction "疾走感があり高級感のある演出"
python -m montage_studio --revise montage.autocine/manifest.json --output montage-r2.mp4 --instruction "最初の3秒はエフェクトを減らす"
```

3D/スキャン用の本人確認ファイル例（目視済みサイドのみ記載、実際に確認していない値をコピーしない）:
```json
{
  "scope": "first",
  "confirmed_same_replay": true,
  "confirmed_exclusive": true,
  "approved": {"BLUE": ["third"]}
}
```
今回の確認を追加して `--capture-options capture.json --confirm-live-capture`（新規のfirst/all、部分修正changed、event取得のみscanでapproved={}）。CLI/GUIで同じリプレイを開いてから操作。未検証ならscope=offの録画経路だけを試す。
Ollamaを選ぶ場合は既存ローカルモデルがある時だけ `--model qwen3:4b`。型契約試験ではモデルの実動作を確認しない。公式資料: https://docs.ollama.com/api/generate ; https://docs.ollama.com/api/tags ; https://docs.ollama.com/capabilities/structured-outputs ; https://ffmpeg.org/ffmpeg-filters.html

正式完成条件は、実素材で対象/リプレイ/同期、3Dカメラ視認性、実プレイと撮影の合成、キル音、画質・FPS、部分修正、負荷、再起動不要の普段の操作性を本人と独立QAで確認した時点。現段階の候補版の合格とは区別する。
