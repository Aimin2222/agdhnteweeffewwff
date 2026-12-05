# Montage Studio — 先行開発 OFFLINE プレビュー（2026-12-05）

## 位置づけ

既存 APP の未統合 Draft #56 を親とする独立追加。親 HEAD:
`b4f8b0af7633da5f362ab84b901b5cde69c8adc0`。
既存UI・TargetLock・Recorder・Scheduler、AutoCine Control Center の通常5部門には変更なし。
ユーザーの制作目標は完全自動 Montage だが、現在は **録画編集プレビューのみ**。正式受入・実機品質・自動3D撮影は未成立。

## 既存実装の調査と再利用

| 既存実装 | 観測した機能 | 今回の扱い |
|---|---|---|
| core/scanner.py | ChampionKill スキャン、ScanResult.events、diagnostics の last_scan_events.json | 既存イベントJSON (normalized/raw) を受け入れ、不完全スキャンを拒否 |
| core/camera.py / camera_clock.py / camera_tuning.py | CameraPlan.scene_keyframes と時刻相対補間 | yaw/zoom/FOV の動的キーを生成、実 CameraPlan で補間互換を検査 |
| core/jobs.py / recorder.py | カメラテンプレート・リプレイ録画・auto edit | 次期撮影接続で再利用。今は実行なし |
| core/effects.py / audio.py | 既存加工・ゲーム音処理 | 既存処理を置換しない。実撮影との接続は次段階 |
| core/smart_camera_director.py | 既存シーン設計 | 軌道・対象可視性の実機検証時に再利用 |

## 技術選定

- FFmpeg/ffprobe + NumPy + Tk：追加の課金API・生成AI・クラウドGPUが不要な実装。FFmpegの既存エンコード/解析/フィルタを使う。今回利用したライブラリ費用は0円だが、PC電力・将来の依存関係/配布ライセンスは別。FFmpegは既存環境を使い、自動インストールしない。
- Riot Replay API：既存アプリの機能を優先して利用する。対応パッチでの実ROFL・時刻・座標・カメラ拘束を確認してから接続する。参考: https://developer.riotgames.com/docs/lol
- AgentShot：外部モデル利用と提供者の料金が関係し得るため必須にしない。Concat：ローカル編集の代替アダプタ候補だが、今回の直接FFmpeg処理よりも必要性が証明されていない。いずれも導入・性能試験なし。FFmpeg公式: https://ffmpeg.org/ffmpeg-filters.html 、 https://ffmpeg.org/ffprobe.html
- 現PC (i7-8700K, RAM 16GB, GTX 1070 Ti 8GB)：CPU側の段階処理、1ショットずつ、音声は縮小サンプリング、参考分析最大180秒/4FPS/160×90。GPUを使う既存機能を破壊しない。実機の速度・メモリ・VRAM・性能は未測定。

## 実装内容

`montage_studio` 独立 Python パッケージ。
1. 素材登録と既存イベントデータ取り込み（録画、ROFL登録、楽曲、参考ローカル動画/URL、対象名）。
2. 2点の同期から試合時刻と録画時刻を対応付ける。0.5%を超える時刻ドリフトは拒否。
3. 楽曲のスペクトル変化・周期性によるビート/強度の推定。低周期性はHOLD、明示ビートデータも利用可。楽器分離は未実装。
4. キル/アシスト/デスを選別、近接イベントを一群にし、主キルの時点を60FPS上の楽曲ビートに一致させる。1x再生でワープなし。採用できないイベントIDを計画に残す。
5. 参考映像の粗いカット候補・テンポ・色/動き傾向を抽出し、カット長に反映。映像自体は流用しない。URLは登録のみ。
6. 楽曲強度とイベント群に応じたカメラキーフレームを計画出力（撮影なし）。
7. ローカル録画をショット単位で切り出し、軽い色調整。ゲーム録画の音声と連続した楽曲を混合し H.264/AAC 1080p60 MP4。既存ファイルは上書き禁止。
8. 全デコード、フレーム/FPS/解像度/音声・映像長/音声ピーク/無音の客観検査。失敗時は新規MP4を確定しない。
9. 素材登録画面と一回の制作開始、進捗、計画とQA JSON保存。範囲指定の部分修正は計画APIのみ（再レンダーなし）。

## オフラインQA

Python 3.12.16 / NumPy 2.3.5 / FFmpeg 7.1.5 で以下を実行。既存 CameraPlan とその依存ファイルを #56 HEAD から読み取り専用取得して試験。

```
python -m compileall -q montage_studio tests/test_montage_studio_preview.py
python -m unittest discover -s tests -p test_montage_studio_preview.py -v
```

20/20 PASS、SKIPなし。イベント同期、重複、対象とコンボ、ビート整合、異常入力・不完全スキャン拒否、部分計画の範囲保全、既存CameraPlan補間、参考特徴量、実MP4生成を含む。
別の合成録画実行は 210フレーム / 3.5秒 / 1920×1080 / 60FPS / 映像音声長同一 / 客観チェック9件PASS。元合成録画は640×360でアップスケールであり、実LoL画質を証明しない。
実書き出しテストではカット前後に楽曲220Hzと録画680Hzがともに残ること、素材SHA不変、既存出力上書き拒否を確認。
GUI表示・Windows・ROFL・実LoL画質・GPU・主観的芸術品質は NOT_RUN。独立専門レビュー/正式受入は未実施。

## 後日のWindows試験（現在は実行不要）

既存APPの別作業フォルダで Python 3.10+、NumPy、Tk、FFmpeg (libx264, AAC) と ffprobe が利用可能であることを確認。出力先はハードリンク対応のローカルファイルシステム（例: NTFS）を使う。
既存の録画、対応ROFL、権利を有する楽曲、参考動画、完全スキャン済み last_scan_events.json、録画と試合の同期2点を準備。素材が正しい試合であることも確認。
`START_MONTAGE_STUDIO.bat` または `python -m montage_studio --gui`。
プレビューで音ハメ・画質・ゲーム音・対応するシーンを確認。オリジナル音源・録画の複数音声トラック分離やキル音のみの個別調整は今後。

CLI用プロジェクトJSON例（実際の素材・プレイヤー名と一致する値に置換）:

```json
{
  "schema": "AC_MONTAGE_PROJECT_V1",
  "recording": "D:/Montage/play.mp4",
  "replay": "D:/Montage/match.rofl",
  "music": "D:/Montage/song.wav",
  "reference": "D:/Montage/reference.mp4",
  "events_json": "D:/Montage/last_scan_events.json",
  "player_aliases": ["PlayerName"],
  "sync": {"match0": 60, "video0": 10, "match1": 300, "video1": 250},
  "preferences": {"camera_intensity": 0.7, "grade": 0.28, "include_deaths": false}
}
```

`python -m montage_studio --project project.json --plan-only`
`python -m montage_studio --project project.json --output preview.mp4`

## 次の工程と完了条件

1. 既存スキャナをGUIから接続、自動同期・映像/イベント照合を開発する。
2. カメラ計画から既存ジョブ/Template/Recorderへ明示アダプタを作り、安全な撮影・再撮影と時刻readbackを確認。対象追従、軌道、被写体可視性、スキル演出は実機証拠が必要。
3. 録画と実撮影映像を共通タイムラインで合成、マスク/追跡/速度/高品質エフェクトは段階的に追加し、参考の特定作品を複製しない。
4. 参考の演出理解、ドロップ/楽器/曲調等の信頼性、自然言語修正、好み保存、部分再編集キャッシュ、客観＋視聴品質の再修正を追加する。
5. 実際のLoL素材で素材登録から一回の制作操作、分析→撮影→編集→品質修正→1080p以上/60FPS MP4を実証し、独立QA/専門レビュー/統合。正式受入はユーザーの確認後。

この先行試験のためにPC起動・タスク登録・Workflow有効化・モデル起動・Issue承認/実行は行わない。AutoCine通常5部門の復旧、既存のHOLD/承認境界を継続して尊重する。
