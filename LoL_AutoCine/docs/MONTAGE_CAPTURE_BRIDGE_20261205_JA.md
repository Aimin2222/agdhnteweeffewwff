# Montage Studio — 等速カメラ撮影計画接続（V1290 / 2026-12-05 JST）

親 APP Draft #58 HEAD `fba96cff19a99698f7352aa8c00488816ee6ee37`。#57録画編集、#58時計OCRは保全。既存core/カメラ/Recorder/LoL専用音声/UI3は変更なし。
本段階は撮影要求の純粋な変換・検査のみ。録画実行・承認済みリプレイの特定・実機カメラ目視QA・動画合成は未接続。

## 研究と実装

- `core/jobs.py` の `record_one_clip` は既存 `Template`／`Kill`、対象 `Player`、明示 start/end を受け付ける。内部 `_setup_clip` は最初のイベントの試合時刻をCameraPlan.kill_time、全イベントをkill_times、Template.scene_keyframesをそのまま渡す。既存録画・ミラー復帰・LoLゲーム音声経路を新設しない。
- `core/camera.py: CameraPlan.speed_at` は third_cinema 等でスローを入れるため、現行1x音ハメ計画へ直接接続すると尺が変わる。初期撮影候補には既存 third + fixed_auto を使用。既存side別構図・TargetLock・動的キーフレーム・FOVの対応を維持し、等速に限定する。スロー等は将来、時間再マッピングと音声QAを独立設計する。
- 新規 `montage_studio/capture_bridge.py` は録画フレーム → 試合秒 → 撮影区間の検査、アンカー/イベント/キーフレームの整合、0.5フレーム以内の区間尺差、イベント相対位置1フレーム以内を判定する。アンカー外、欠損、非数、重複、不正範囲はHOLD。キーフレームの平均変化率は暫定上限 yaw 90度/秒、zoom 40%/秒、FOV 25度/秒。これは実際の滑らかさや可視性の保証でない。
- `project.prepare` に `capture_handoff` を追加。従来の録画プレビューを止めず、各候補を WAIT_REPLAY（登録待ち）、WAIT_LIVE_EVIDENCE（実機証拠待ち）、HOLD_CAPTURE_PROPOSAL（計画不適合）と表示。同期アンカーも保存。全体は PLAN_ONLY_NOT_AUTHORIZED、recorded=false。部分修正時は旧派生計画を STALE_REBUILD_REQUIRED として無効化。
- `bind_capture_arguments` は純粋関数。呼出側の同一リプレイ確認、Completeな既存ScanResult、明示Playerと対象別名、対象サイドのthird目視QA承認台帳、除外一覧、元イベントと新しいスキャンのID・時刻・参加者・役割の一致を要求。実型Template/Killを生成するが、record_one_clipは呼ばない。KILL/ASSIST/DEATHは入力イベントに照合し、被写体やスキル座標を推測しない。
- GUIは撮影計画件数の要約をログに表示し、従来の録画プレビュー開始ボタンから勝手にROFL撮影を行わない。新依存・ネット通信・モデル・Windows設定・Task変更なし。

## QA（Linux / オフライン）

Python 3.12.16、NumPy 2.3.5、FFmpeg 7.1.5、Tesseract 5.5.0、Pillow 13.0.0。必要な親HEADのソースを読み取り専用取得して実施。追加インストールなし。

```
python -m compileall -q montage_studio tests/test_montage_capture_bridge.py
python -m unittest discover -s tests -p "test_montage_*.py" -v
```

**40/40 PASS、SKIPなし。** 新10件: 実既存Template/Kill型への変換、合成RigInfoを使うCameraPlanの101点×2ショット等速・範囲・軌道変化、同一リプレイ確認不足・スキャン不完了/尺不足・対象誤り・サイド承認/除外・イベント変更・時刻/キーフレーム不正・部分修正時の無効化。既存30件: 合成録画の1080p60 H264/AAC、連続BGMと録画音、原本と出力上書き保護、実OCRと同期まで回帰PASS。
試験中に、最初の数値軌道fixtureはRigInfoを渡しておらず固定オフセットだったため失敗。既存CameraPlanの適切な合成fpsリグを与え再試験しPASS。ライブリグ取得を証明するものではない。
試験fixtureの2要求: shot-001 1.0–2.5s/90 frames/イベント1、shot-002 4.7–6.7s/120 frames/イベント2,3。実LoLの時刻精度・作品の画質・撮影・GPU・Windows/Tk外観・独立専門レビュー・正式受入はNOT_RUN。

## 今後必要な接続

1. Ownerによる対応パッチ/ROFLの同一リプレイ確認、対象の一意性・fresh scan、サイド別実機QA台帳、独占ジョブ、停止・復元、LoL音声factoryの準備。現在このホストは未実装。保存計画の上書きや任意パスを許さない。
2. 既存record_one_clipへの明示的実行ホストで、初回1ショットのみ安全に撮影し、rig fallback/対象ロスト・カメラAPI失敗・開始と終了・実フレーム/音声時間・キャンセル・ユーザー目視を確認する。失敗はHOLD、未検証の撮影結果を編集素材に昇格させない。確実なLoL専用音声を使用し、既存テイク/元録画を上書きしない。
3. 撮影素材の共通タイムラインとの合成、FFmpeg部分再レンダー・修正履歴、音楽/演出分析adapter、任意のOllama等。Windowsの実機は本人後日検証。#612/#617候補本文の回収/独立レビューは別途必要、統合済みとは見なさない。

通常5部門管理側はV1289の新Office UI稼働を維持し、再起動後QAは本人都合で延期。本開発は個別の自動実行Issueの起動/承認ではない。
