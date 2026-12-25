# 生成担当の報告手順（fix235）

Aimin「聞いたらこたえられるようにしといてね」。
montage_58では担当が約2分間隔で記録していたのに、
親への中間報告経路が無く、44分間「段階未確認」に
なった。記録だけでは報告ではない。

## 聞かれたら即答する経路

親（聞く側）は担当の返事を待たず、progressを直接読む:

    python -m montage_studio.progress_status <output.mp4>
    python -m montage_studio.progress_status <dir> --json

段階名、完了n/9と%（根拠付き）、shot何/何、attempt、
失敗・修正・再試行回数、待ち理由、最終更新時刻が
1コマンドで出る。分からない所は「未確認」と出す。

## 生成担当（書く側）の義務

次のたびに、ポーリング記録とは別に、親へ1行の中間
報告を送る。完了時にまとめて返す形は禁止。

- 段階遷移（9段階の開始/完了）
- attempt失敗（時刻、attempt番号、shot、理由原文）
- 修正（fix番号、何を直したか、テスト数字）
- 再試行開始（attempt番号、checkpoint再利用shot数）
- 停滞警告・予算超過warn

報告テンプレート（1行）:

    [中間] 段階=<stage> 完了=<n>/9 shot=<n>/<total>
    attempt=<n> 失敗=<n>回 修正=<n>回 再試行=<n>回
    待ち=<waiting_for> 理由=<失敗/修正の要点>

## 禁止

- 無修正retryループ（失敗したら理由記録→根本修正→再開）
- 失敗・修正・再試行を完了報告まで伏せること
- %を経過時間から作ること（分子/分母の根拠必須）

## VM / PC 分担（fix236）

Aimin「montage作成ではPCのGPU・スペックを使ってよい。
VMとPCのいいとこどりで速く」。既定はこの分担で、
どちらか一方に寄せない。

| 担当 | やること | やらないこと |
|---|---|---|
| VM | 判断・準備: 計画、コード修正、テスト、ログ解析、progress確認、報告 | PCのGPU作業の代行、撮影 |
| PC | 撮影（Replay API）、GPU render（NVENC/scale_cuda/libplacebo）、Ollama判断 | VMで済む準備作業の待ち |

- GPU renderが既定経路。probe失敗・GPU失敗
  （access violation等）のときだけcpu-safeへ落とし、
  理由を名前付きで記録してdegradedにする
  （`[GPU-ROUTE] path/reason/degraded`、`[DEGRADED]
  gpu_probe_failed_cpu_safe / gpu_cpu_safe_fallback /
  gpu_circuit_tripped_cpu_safe / gpu_lut_cpu_fallback`）。
- benchでCPUが速いと実測されたブロック
  （encode/scale/lut）は `bench_measured_cpu_faster:*`
  と名前付きで記録する。degradedではないが、
  無言のCPU経路にはしない。
- PC作業中はVM側で並行できる準備（次fixの実装・
  テスト・ログ解析）を進め、PCを待たせない。
  逆にPC撮影中は撮影を遅らせる並行renderを
  gate（撮影中2、撮影後4）以上に増やさない。
- 聞かれたら答えるprogress確認は上の
  `progress_status` 1コマンド。段階名・shot何/何・
  attempt・失敗/修正/再試行回数・待ち理由・
  最終更新を根拠付きで答え、分からない所は
  「未確認」と言う。経過時間から%を作らない。

## 撮影短縮の現状と残り（fix236、推測と実測を分ける）

実測済み（既存記録）: 撮影はlossless VP9で区間の
約3〜7倍の壁時計（montage_58撮影約1406秒が最大）。
prerenderは撮影と並行（gate 2→4）。

fix236で実施:
- render cache hit 0/11の主因修正: prerender cfgに
  AI base grade（ai_base_*）が無く、render側だけ
  付くため全shot cfg_changedだった。両経路で
  `_apply_base_grade_cfg` を共有し、ピクセルに
  効かないcfg項目（音量・ai_beat_pulse・critic/VLM
  設定等）とshot診断項目（game_audio等）を指紋から
  除外。critic roundのgrade/mix用cfg変更でshot
  cacheが全滅しないようshot cfgをsnapshot。
  効果見込み: prerender再利用が本来の率に戻る
  （再render回避分。分数はPC実測待ち＝推測）。
- HUD/nearClipを撮影sessionで1回だけ適用・復元
  （shot毎にread-back検証、reset時は再適用）。
  1shotあたりReplay API往復を約4回削減（推測:
  11shotで数秒〜十数秒）。
- 撮影後probeを2回のffprobeから1回に統合
  （shot/chunk毎にprocess 1回削減、推測: 数秒）。

未実施（PC実測してから判断。分数は推測）:
- effect_peak VLM判断がshot間に直列で入り、
  その間リプレイが遊ぶ。次shot撮影と並行化
  できるが、VLMと撮影・prerenderのGPU競合で
  撮影が遅くなる可能性（fix150の前例）。
  見込み: 判断時間のうち撮影と重なる分。
  まず判断時間の実測ログで上限を確定する。
- 軌道サンプリング（preflight、4倍速）が
  killer/victim×shotで直列。同一人物の重なる
  窓をunion化して1回で読めば重複分を削減
  できるが、cache keyと窓の対応付けの検証が
  必要。見込み: 重なり窓の分だけ。
- 1x game-audio passは区間長ぶん直列で必須
  （pitch保存のため圧縮不可）。短縮余地は
  seek待ちとpoll間隔のみで小さい。
- capture pass（複数パターン撮影）はAI判断で
  決まる撮影回数そのもの。プログラムで削らない
  （fix210）。削るならAI計画側の判断材料を増やす。
- glitch repairで素材が差し替わったshotは
  prerender再利用不可（正しい無効化）。repairを
  prerender前に寄せれば再利用率が上がるが、
  撮影直列区間にrepairが入るトレードオフ。
  repair発生率の実測が先。
