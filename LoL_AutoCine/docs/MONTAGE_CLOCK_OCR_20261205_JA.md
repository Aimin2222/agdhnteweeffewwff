# Montage Studio — 試合時計のローカル自動同期（2026-12-05 JST）

## 範囲

親 Draft #57 HEAD `3744a308fe36c7b350a2c160d9e1ee739d061be4`。
既存 LoL カメラ/TargetLock/Recorder/音声/既存UIの変更なし。
録画編集プレビューに同期推定オプションのみ追加。ROFL解析・実撮影はまだ未接続。

## 方式

- 録画のHUD試合時計（MM:SS）に対し、ユーザーが矩形を正規化座標 x,y,w,h で登録。録画とイベントが同一試合、連続録画で途中カット/停止なしの明示確認が必要。
- FFmpegによる局所切り出しと実フレームのPTS (showinfo)。Tesseractのローカル英語OCR（PATHに既存実行ファイルがある場合のみ）。低信頼/非時計書式を棄却、縮小・拡大/極性の別前処理を最大3種。ネット/ダウンロード/有料APIなし。
- 短い録画は3窓、30秒以上は5窓。各12サンプル/最低9読取。MM:SSは秒未満を切り捨てる時計と仮定し、各サンプルからoffset区間を作る。全窓に共通な区間が狭ければ時刻差推定、最大半幅0.16秒。時刻ジャンプ・停止・低精度・矛盾はHOLD、手動2点同期を選び直せる。
- 検出窓範囲外のイベントは採用しない。動画開始/終了の短い余白や区間外のイベントは利用できない。
- 推定は時計表示の量子化/PTS整合を表すのみ。HUD時計固有遅延、全フレーム連続性（窓間）、ROFLの一致、実際のキル表示タイミングは未証明。QA計画に NOT_VERIFIED/NOT_CALIBRATED を記録。0.16秒以内が実プレイで保証されるわけではない。
- 手動同期との二重指定禁止。OCR不足時に自動で推測値を使わない。
- 手動同期UIは従来どおり利用可。OCR設定はチェックで展開する。実処理はworker、Tkへの操作はメインスレッドのみ。Windows GUI外観は未検証。

## Offline QA

```
python -m compileall -q montage_studio tests/test_montage_studio_preview.py tests/test_montage_sync_ocr.py
python -m unittest discover -s tests -p "test_montage_*.py" -v
```

既存20件＋新10件、30/30 PASS、SKIPなし（Linux Python 3.12 / FFmpeg 7.1.5 / Tesseract 5.5.0、既存 CameraPlan を親HEADから取得）。
合成320×180/60fpsの時計録画、実TesseractとFFmpegで試行、既知offset 123.37s → 推定123.35s、区間半幅0.068333s、3窓36読取（別の同条件時計分析）。
最初の単一前処理では複数時刻の認識不足HOLDを確認、認識閾値は下げず別前処理を追加。
新回帰テストは時計録画＋録画音＋イベント2件＋明示ビートから実1080p60 MP4の書き出し/客観QAまでPASS。
時計停止・逆転/誤読・窓間offsetドリフト・不足・ROI異常・未確認素材・手動/自動GUI入力分岐の拒否/動作確認。
実LoL画面、タイミングの実測精度、Windows/GUI/NVENC/ROFL撮影、正式受入は未実施。

## Owner Windows試験（通常5部門復旧とは別）

別作業フォルダで通常権限PowerShellから、Python/NumPy/TkとFFmpeg, ffprobeの存在を確認して上のテストを実行。テスト用実OCRはTesseractとPillowおよびフォント（AC_MONTAGE_TEST_FONTに既存のDejaVuSansMono等を指定）が存在する場合のみ実行。Windows標準でないフォントの存在を仮定しない。未導入の場合は SKIP と報告し、無断でインストールしない。
GUI: `python -m montage_studio --gui`。先行版の手動同期でまず録画プレビューを確認。既存 Tesseract + eng があれば、同一の連続録画の時計部分を画像寸法で割った矩形（例示値は実素材へそのまま適用しない）と対象区間を登録して自動同期。認識不足HOLDなら手動同期に切替える。
既存素材の上書き不可。出力は新規ローカルNTFS先。診断には計画/QA JSONを使い、実素材や個人パスをGitへコミットしない。

## 次工程

既存scannerの実機データ取得・同一試合の検証、実録画でHUD時計の遅延やキル時点とビートのずれを測る。
カメラ計画→既存Template/record_one_clip接続と3D撮影、共通タイムライン合成、演出・部分再撮影を次段階に進める。
