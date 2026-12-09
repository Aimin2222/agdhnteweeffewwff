# 自動確認と実機確認（2026-10-20）

## 自動確認

- 指定報告書のモック原本: 全面UI案8 PNG、テストUI案6 PNG。各 `MANIFEST.json` のSHA-256と14/14一致。
- `tests/test_ui_layout_integration.py`: 従来4件に加え、9案全切替でカメラ・シーン選択・中央ミラーを保持するテストを追加。WindowsのTk環境で複数Tk rootを1プロセスで作るとTclの初期化エラーが不定期に出るため、個別プロセスで実行。
- `tests/test_portable_capture_command.py` とカメラ軸・GPUキャプチャ・GPUミラー: 合計60件通過。
- Work UI、ミラー、60fpsキャプチャの選択テスト: 19件通過。まとめ実行時にTk init.tcl読込エラーが1件出たが、該当テスト単独では通過。この実行上の問題は未解決。
- 実Tk画面のスクリーンショット: 9案の各1366×768画面と一覧、既存A/BとBのTkスケール125%相当。`screenshots/` に保存。画面キャプチャは対象Tkウィンドウを指定し、別アプリの誤撮影を防ぐ。
- 先行ZIPでは `_internal/VERSION.txt` が欠落し、ユーザー環境で起動時の `FileNotFoundError` が発生した。配布スクリプトにVERSION同梱・必須ファイル検査・GUI EXEの `--smoke-test` を追加。先行ZIPは使用しない。

## 実機で残る確認

- LoLリプレイへ接続した試合全体スキャン、10人取得、シーン選択。
- WGCミラー、TargetLock、BLUE/REDと各カメラの構図、固定自動／フルオート。
- Work枠・FX・6登場アニメーションのミラーと動画出力での同期。
- GPU/NVENC、ゲーム音声、1920×1080/60fpsの実動画。
- 1920×1080の実ディスプレイとWindows OS表示倍率125%での配置・クリック領域。

実機確認がない項目は「合格」としない。友達のテストは `TEST_GUIDE_JA.md` の順に進める。
