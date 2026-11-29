# Metabolism / Anchor（節目）

> 開発者向け概念リファレンス。**全体の位置づけ**は [landscape §6](../overview/landscape.md)、**設計意図**は intent [`cache_lifecycle_control.md`](../intent/cache_lifecycle_control.md) / [`cached_head_architecture.md`](../intent/cached_head_architecture.md) を参照。

## 一言で

[Session](session.md)（短期記憶）が継続不能になると発火する節目のイベントが **Metabolism**、その起点を指すマーカーが **Anchor**。

## 役割

Metabolism は短期記憶を区切り直す節目であり、同時に**短期記憶と長期記憶をつなぐ**。ここで短期記憶（[head](session.md) snapshot）を再構築しつつ、長期記憶への結晶化（[Chronicle](chronicle.md) 圧縮・[Memopedia](memopedia.md) Fragment 生成）をまとめて実行し、新しい Session を開始する。

## Metabolism（短期リフレッシュ + 長期結晶化）

### 発火条件

**提示コンテキストの予算超過** = 上限超え / トークン閾値超え。これが自動発火の**一本**（intent [`arasuji_levels.md`](../intent/arasuji_levels.md) §3/§13、2026-07-29）。cache TTL 切れは発火条件では**ない** — TTL は「キャッシュが期限切れになった」という有効状態を示す情報にすぎず、提示範囲を変えない（§13 設計決定 1。旧「TTL 失効で最小ロード + 会話前の Chronicle 生成」は撤去済み）。

**context 過剰の判定は文字数の二数** = 上限と残す量（2026-07-28、intent [`arasuji_levels.md`](../intent/arasuji_levels.md) §9）。旧「モデルごとのメッセージ数」は 2026-07-25 に単位ごと廃止（3段階の閾値 (watermarks) へ）、そのうち低閾値 (low watermark) は 2026-07-28 に eviction から未使用化（残す量が保護を兼ねる）を経て、**2026-09-04 に廃止**（最後に残っていた役割 = anchor 未確立時の初期読み込み量は残す量を流用する。発話直前の最終防衛ライン §15-5 が提示ウィンドウを残す量まで埋め直すため、独立した値として効く場面が無かった — [issue](../issues/archive/watermarks_unsatisfiable_when_perception_is_large.md) 設計決定 5）。モデル JSON や旧 DB に残る `metabolism_low_chars` キーはエラーを出さずに無視される。

| 数 | 意味 | 組み込み既定 | モデル設定キー |
|---|---|---|---|
| 残す量 | 圧縮した後に残す直近の**会話の行**の文字数 = 保護範囲。**主語は会話の行だけ**（知覚ブロックは消費しない — 2026-09-03 設計決定。スペル結果・通知などの機構名義の行も消費しない — 2026-09-04 設計決定。機構行は圧縮の対象には含まれたまま、数えないだけ）。上限との差がバッファで、発火は「たまに・まとめて」になる（キャッシュ保護）。anchor 未確立（新規ペルソナ / 修復直後）の初期読み込み量もこの値 | 20,000 | `metabolism_target_chars` |
| 上限 | これを超えたら発火（未設定 = null なら `token_triggered` のみで発火）。**主語は実際に送る合計**（会話の行 + 知覚ブロック） | 60,000 | `metabolism_high_chars` |

**しきい値はこの一組だけ**（2026-09-09、intent [`presented_context_reduction.md`](../intent/presented_context_reduction.md) 設計 3）。2026-09-05 に置いた知覚専用の2つの閾値（`perception_high_chars` / `perception_target_chars`）は廃止した — 「会話を圧縮しても減らせない大物」だった操作通知と現在地でない部屋の様子が、Metabolism の瞬間の知覚データの短縮・通知除外（`reduce_presentation`、下の「発火時にやること」3）で減るようになったため、知覚だけの上限を持つ理由が消えた。モデル JSON や旧 DB に残る `perception_*_chars` キーはエラーを出さずに無視される（`metabolism_low_chars` と同じデータ互換の形）。規則で短縮しても合計が上限を下回らない回は、サイレントに切り捨てずに超過フラグが立つ（`perception_over_budget`）。

なお、廃止したのは「知覚の合計がしきい値を超えたら古い側を通知から除外する」というトリガーだけで、**除外した境界を保持する仕組みは残っている** — 廃止前に除外された区間はそのまま提示に戻らず、跡地の機構名義の一行（`[省略された記録]` + 件数）も出続ける。件数は除外した**記録の数**であってバッチ（1 回の知覚）の数ではない。DB 記録は無傷なので、その期間の Chronicle 生成が実行されれば材料として使われる。

**組み込み既定はプリセットの「デフォルト」そのもの**（2026-09-09 まはーの設計決定）。全体設定の画面は 3 段のプリセット（多い = 40,000 / 120,000、デフォルト = 20,000 / 60,000、少ない = 10,000 / 30,000）と「カスタム」を出す。どの段も 残す量 : 上限 = 1 : 3 で、幅（上限 − 残す量）が整理の頻度を決めるので、小さい段ほど整理の LLM 呼び出しとキャッシュの再読み込みが増えうる（画面はその注意書きを添える）。定義は `saiverse/model_configs.py` の `METABOLISM_PRESETS` の一枚に置き、`GET /api/config/metabolism-defaults` の `presets` として画面へ渡す（画面に数字を書き写すと、既定を動かしたときにプリセットだけ古くなる）。

**閾値 (watermarks) は三層で決まる**（2026-09-03）: **組み込み既定 < 全体設定 < モデル定義**。

| 層 | どこで編集するか | 保存先 | 意味 |
|---|---|---|---|
| 組み込み既定 | 編集しない | `saiverse/model_configs.py` の `BUILTIN_METABOLISM_*_CHARS` | 何も設定していないときの値（上表） |
| 全体設定 | 全体設定画面 → 環境タブ「ペルソナに送る量」（`GET/PUT /api/config/metabolism-defaults`） | `user_settings.METABOLISM_{TARGET,HIGH}_CHARS`（NULL = 未設定） | モデル定義にキーが無いモデルが従う既定。プリセットを選ぶとここへ書かれる |
| モデル定義 | モデル編集 UI の専用欄（`metabolism_*_chars`） | モデル JSON | 数値を書いたモデルはそれが勝つ。null = その閾値を持たない = Metabolism なし（モデル単位のオプトアウト。全体設定では表せない） |

解決は `saiverse/model_configs.py` の `resolve_metabolism_watermarks` の一箇所（キー無し → 全体設定 → 組み込み、キーあり null → None。全体設定は不変の写像を一枚だけ読み、そこから2つの閾値をまとめて解くので、差し替えの途中で新旧が混ざった組にはならない）。全体設定の真実は DB で、起動時（`saiverse_manager`）と保存成功時（API）に `set_global_watermark_defaults` でモジュール変数へ写すので再起動は要らない。

**保存時検査**（`api/routes/config.py` の `_watermark_constraints_error` 一本。モデルの作成・更新・複製・チャットからの保存・全体設定の PUT が全部ここを通る）は二つ:

1. **型**: 数値でも null でもない値を弾く（実行時はエラーを出さずに既定値へフォールバックするが、保存の入口では教える）。
2. **順序**: 残す量 ≤ 上限。空欄のキーは**全体設定込みの実効既定**で埋めて比べる。

（2026-09-05 に置いた三つ目の「余裕」の検査 — 整理をはじめる量 − 残す量 > 知覚の上限 + 余裕 — は、知覚専用の2つの閾値ごと 2026-09-09 に撤去した。二系統をまたぐ検査だったので、系統が一つになった時点で問い自体が消えている。この検査が保存を拒み続けた実害の記録は [issue](../issues/archive/watermarks_unsatisfiable_when_perception_is_large.md)。）

逆向きも守る: 全体設定の変更が、閾値の一部だけを書いている既存モデルの実効の組を壊す（例: target=25万 だけ書いたモデルがあるのに全体の high を 6万 に戻す）ときは保存を拒み、エラーはそのモデル名を挙げる（先にモデル側を直すか空欄にする）。既に保存済みの壊れた組は起動時に直さない — 実行時の縮退（閾値逆転のクランプ）が受け止める。

2026-07-30 に撤去した「閾値のグローバル上書き」（`POST /api/config/metabolism`）とは別物 — あれは会話ごとの画面に置かれた揮発性の一本の上書きで、効く範囲が画面から読めなかった。今回の全体設定は全体設定画面に置かれた永続の**既定**で、モデル定義が明示的に上書きできる。

数え方は**提示される提示コンテキストの文字数**（圧縮区間は digest に置き換わった後の量）。2026-09-02 のまはーの設計決定で、数える単位は「**実際に送る中身**」= 保存済みの会話行 + 送信直前に差し込まれる知覚（部屋の様子。保存行を作らないため勘定から丸ごと漏れていた — [issue](../issues/archive/context_accounting_excludes_injected_rows.md)）。ただし**合計を見るのは上限（発火）側だけ**（応答後の自動発火、返答前の緊急圧縮、期限切れ時の事前圧縮の中間値、要約漏れの修復 (`coverage_repair`) の `fold_needed`、context-status の `presented_chars`）。**残す量（保護範囲）側は会話の行だけ**を見る — 古い会話の圧縮 (eviction) 計画の保護境界、§15 履歴の復元 (`window_refill`) の不足判定と予算、§15-3 要約表示への再圧縮 (`_refold_raw_view_folds`) の終了条件、手動整理の事前チェック（ガード処理）、「要約表示への再圧縮 (`_refold_raw_view_folds`) だけで収まったか」の早期完了、要約漏れの修復 (`coverage_repair`) の圧縮境界（2026-09-03 まはーの設計決定。2026-09-02 の統一が保護範囲にまで及んで会話を圧縮しすぎた事故 — [issue](../issues/protection_quota_consumed_by_perception_blocks.md)）。合計が上限を超えているのに会話の行が残す量以下なら圧縮できるものは無く、整理は LLM を呼ばず引き返す（警告はペルソナごと 1 度、context-status の `perception_over_budget` / `window_rows_chars` に出る）。「材料の量」で測るのはあらすじの要約済み判定の基準値 U だけで、そちらは従来どおり（2026-08-29 設計決定）。閾値は上の三層（組み込み既定 < 全体設定 < モデル定義）で決まり、モデル定義の null = その閾値を持たない = Metabolism なし が唯一のオプトアウト。旧グローバル上書き（`POST /api/config/metabolism`）と ON/OFF トグルは 2026-07-30 に撤去（landscape §9）。現在量は `GET /api/people/{id}/context-status`（read-only、§15 履歴の復元 (`window_refill`) 込み）でチャットオプションに表示される。

### 実行点（予算超過の一本 + 手動 + §14 の保守経路）

| 実行点 | 場所 | 発火条件 |
|---|---|---|
| **応答後（自動）** | `sea/runtime.py` run_meta_user 末尾 → `maybe_run_metabolism` → `run_metabolism` | watermark 超過 / トークン閾値（`_metabolism_token_triggered`） |
| **手動** | `SessionLifecycle.run_manual_compaction`（ペルソナメニューの「溜まった会話をあらすじにまとめる」/ Chronicle タブの生成が合流。2026-09-01 に両方とも背景ジョブ `POST /api/people/{id}/arasuji/generate` へ一本化） | ユーザーの明示操作。範囲規則は自動と同一（残す量より古い側だけ） |
| **返答前の緊急圧縮**（§14-3） | `run_meta_user` 冒頭 → `maybe_run_emergency_precompaction` | 話しかけた時点で上限 (high watermark) を**既に**超過しているイレギュラー（休眠 model の復帰等）。原因不問の回復措置で、status イベントで通知（同意は求めない） |
| **期限切れ時の事前圧縮**（§14-4） | EventScheduler の定期監視ワーカー (`cold_precompaction`、10 分周期）→ `cold_precompaction_status` / `run_cold_precompaction` | 全アンカー行が期限切れ（失効）になった + 提示ウィンドウが残す量と上限の**中間**を超過。Chronicle 生成の総作業量は圧縮する時期によらず不変なので、前倒しで「キャッシュ失効状態での再開時に定価（キャッシュ非適用）で読み込むコスト」だけが消える。Chronicle 生成が有効（自律確認 ON）な persona のみ。**加えて、前回の試行から保存行の状態が変わっていない persona には圧縮を試さない**（2026-09-10、intent §14-4 追補 — 記録はプロセスのメモリだけで、再起動と設定の再読込で消える） |
| **応答前の履歴の復元 (`window_refill`)**（§15、2026-07-30 / 再設計 2026-09-05） | `run_meta_user` 冒頭 → `maybe_run_window_refill`（**全 pulse_type**、最終防衛ラインの直前） | Pulse 開始時点で提示ウィンドウの**会話文が目標量（残す量）を下回っている**（閾値引き上げ後の既存ペルソナ / ほぼ全件 Chronicle 生成済みでアップデートしたペルソナ）。あらすじがどこにあるかを問わず**いちばん新しいあらすじから順に丸ごと展開し**、会話文が目標量に達したら終了 — **Chronicle 生成も LLM 呼び出しも無し**（圧縮区間に「生で見せる」印 `presented_raw` を付ける + 古い側は一次あらすじの `source_ids` から記録を合成してアンカーを巻き戻す）。読む範囲を字数で切る「予算」は無く、材料に読めない行があっても読める行だけで展開する。実際に送る合計が上限を超えても展開した結果は保つ（WARNING のみ）。再圧縮は要約表示への再圧縮 (`_refold_raw_view_folds`) だけで既存あらすじを再利用（`_refold_raw_view_folds` が古い会話の圧縮 (eviction) 計画より先に走る） |
| **発話直前の最終防衛ライン**（§15-5、2026-09-04） | `run_meta_user` 冒頭 → `ensure_window_floor`（履歴の復元 (`window_refill`) の直後、**全 pulse_type**） | 提示ウィンドウの**会話の行**が残す量を下回ったまま発話させない不変条件。履歴の復元 (`window_refill`) がどんな理由で不足分を埋め切れなくても、起点より古い会話を不足分だけ**生で**読み足す（あらすじの段に関係なく。覆うあらすじがあれば `presented_raw` の圧縮区間として記録）。発火は上流の失敗の印 — WARNING と context-status の `window_floor_applied_at` に残る |

範囲規則は削る側の 4 経路とも同一（残す量より古い側だけ）。履歴の復元 (`window_refill`) はその対称（目標量 = 残す量まで復元する。いちばん新しいあらすじから丸ごと、字数の予算は無し。仕上げに合計を上限と比べるが超えても展開した結果は保つ）。最終防衛ラインはあらすじに依らず生で読み足す（材料があるかぎり会話の行は残す量を下回らない）。§14 の 2 経路は撤去した旧②④の復活ではない — 全量掃きせず・同意を求めず・会話開始を（非常時以外）ブロックしない（intent §14-5 の検証）。

**旧実行点2つは 2026-07-29（intent §13）で撤去された**: ①会話前（anchor TTL 失効時の `runtime_context.py` Case 3 での全量 Chronicle 生成 + 最小ロード）②セッションクローズ（gold_panning からの前倒しの全量 Chronicle 生成）。どちらも予算超過と無関係に Chronicle 生成を発火させ、「発火はたまに・まとめて」（intent §3-2）に反していた。過去に「会話前経路は grep で見落とされ続けた」経緯があるため記録しておく — 現在は `generate_chronicle` の直接呼び出しは自動経路には存在しない。

### 発火時にやること

1. 全 Section に `capture(live_state)` を走らせて**短期記憶（head snapshot）を再構築**
2. 同時に**長期記憶への結晶化**（履歴圧縮・Chronicle 化・Fragment 生成）をまとめて実行
3. **提示の節約**（2026-09-09、intent [`presented_context_reduction.md`](../intent/presented_context_reduction.md) 設計 1・2）: head を再生成した**後**に、用の済んだ操作通知（スペルの増減・コア記憶などの操作のお知らせ — head が今の状態を見せた時点で重複）を提示から除外し、**現在地でない部屋の様子**を一行へ短縮して画像も外す。やるのは記録の追加だけで、DB 記録の行も確定文面も書き換えない — 短縮後の内容は提示コンテキストを組み立てる際にコピー上で生成される。**この短縮 (`reduce_presentation`) が起きるのは Metabolism の瞬間だけ**（移動や発言で提示の途中を書き換えるとプロンプトキャッシュの前方一致が割れる）。実装は `sai_memory/presented_reduction.py`、発火は `SessionLifecycle.reduce_presentation`（head の再生成 → 知覚データの短縮・通知除外、をこの順で行う単一メソッド）。**操作通知が除外されるのはモデルごと**（2026-09-10）: head は (persona, model) ごとに再生成されるので、あるモデルの Metabolism で全モデルの提示から通知を消すと、head が凍結されたままのモデルは変更を知る手段を失う。だから通知の境界はモデルを主キーにした表（`perception_notice_presentation`）で持ち、そのモデルの head を**再生成できた回だけ**進める（`on_metabolism` は失敗を `False` で返すので戻り値を見る）。部屋の様子は head に載らないので、短縮済みの印はペルソナ共通のまま。**Metabolism 本体へ入れずに終了する回にも短縮処理 (`reduce_presentation`) が走る**（同日）: 事前チェック（会話の行が残す量以下）・古い会話の圧縮 (eviction) のスキップ（Chronicle 生成や Sluice (記憶抽出) の失敗）・429 レート制限後のクールダウンはどれも本体に届かないので、そのままだと提示が増え続ける。これらの回は `has_pending_reductions` が未処理の短縮対象ありと判定したときにだけ head の再生成 + 短縮・通知除外を走らせる（LLM は呼ばない。対象が無ければ再生成ごとスキップするので、同じ状態が続く間にプロンプト先頭 (head) が毎ターン書き変わることはない）
4. **新しい Session を開始する**

`resolve_metabolism_anchor` のフォールバック順（intent §14-2、2026-07-29）: 当該モデルの anchor 行（**キャッシュ有効期限内であれば絶対に動かさない**。期限切れ（失効）で、かつ Chronicle 生成の未要約の先頭位置 (frontier) より後ろなら、未要約の先頭位置まで前進して永続化 — Chronicle 生成なし・LLM 呼び出しなしの行更新のみ。**Sluice (記憶抽出) の処理済み位置マーカーを越えて前進するときは、越えた範囲〈Sluice 未通過〉を memory.db の `sluice_skipped_spans` に記録してから進む — 記録が書けなければ前進しない**。通っていない範囲はユーザーに分かる状態で明示し、後から通せる、が制約〈旧「処理済み位置マーカーの次を上限として止める」は 2026-09-08 に撤回。経緯は intent [sluice_coverage_gaps](../intent/sluice_coverage_gaps.md)〉）→ 行が無ければ未要約の先頭位置 (frontier、Chronicle の `source_ids` から導出。行は LLM 成功後の touch が作成する) → 未要約の先頭位置より先の他モデル行があれば借用（Chronicle 生成なしで前進する設計の persona 等）→ どれも無ければブートストラップ最小ロード。**実装済**。

起点は memory.db に実在する発言を指す。実在しないと確かに分かった起点は、その行を消して、そのモデルで初めて話すときと同じ道で提示ウィンドウを始める（他モデルの行なら借用しない。確かめる照会が失敗したときは消さない。プレビューの読みは行を触らない）（2026-09-29、[issue](../issues/archive/dangling_session_anchor_refuses_every_pulse.md)）。

**Chronicle 生成の未要約の先頭位置 (frontier)** = 「どこまで Chronicle 生成が終わっているか」の境界。真実は Chronicle 自身（一次エントリの `source_ids`）が持ち、anchor とは独立した persona 単位の概念（`get_frontier_anchor_id`）。anchor 行が全部消えても未要約の先頭位置は Chronicle 生成結果と一緒に残る。

> ⚠️ **短期 → 長期の選別（要整理）**: 短期記憶に流入する情報がすべて長期記憶に残るべきとは限らない。特に**システム通知**（入室・アイテム増減など）は「その場で分かればいい」情報。現状は Chronicle 生成時に除外しているが、そもそも長期記憶（生ログ）側に渡さない入口選別の方が綺麗（→ [issue](../issues/short_term_to_long_term_memory_filtering.md)）。

## Anchor（節目のマーカー）

Metabolism の起点を指すマーカー。

- anchor は **`session_anchor` テーブル**（1 行 = 1 (persona, model)、列 = `ANCHOR_MESSAGE_ID / TTL_SECONDS / UPDATED_AT`）に持つ（§6-3a、2026-07-17。旧 `AI.METABOLISM_ANCHORS` 単一 JSON 列は backfill の変換元としてのみ残存）
- `UPDATED_AT` は prompt cache write 時刻で、LLM コール成功後に `touch_anchor_after_llm_call` で touch される。書き込み先は **usage.model（実際に応答した model）**、touch する anchor は prefix 組成時の値を `state["_prefix_anchor_id"]` で call-local に運ぶ（persona 属性経由は廃止 — §6-5）
- `UPDATED_AT + ttl < now` で TTL 切れ = **キャッシュが期限切れ（失効）**になったという有効状態の情報。keep-alive / 定期監視ワーカー (`cold_precompaction`) / Sluice (記憶抽出、旧 gold_panning) の defer 判定が読む。**勝手に提示範囲を縮小しない**（§13 — 旧「TTL 切れ → 次の context 構築で Metabolism trigger」は撤去）。ただし完全に失効した後は保守作業の解禁条件になる（§14 — 失効したアンカーの未要約の先頭位置 (frontier) への前進・期限切れ時の事前圧縮。判定式は `_anchor_entry_is_hot` の関数一つ）
- **二層分離（§6-5、2026-07-17）**: Chronicle 生成は persona に一度（DB 記録テーブル `execution_ledger` の再実行しても安全な (冪等) claim `metabolism.run`）、退役（anchor 前進）は model ごと。**退役は Chronicle 生成の成功（status ok / disabled）を条件に実行され**、Chronicle 生成の失敗時は据え置き → 次回自然再試行（S2 根治）

**実装済**。

## 実装

- 発火・アンカー解決: `sea/runtime.py` / `sea/runtime_context.py` / `sea/session_lifecycle.py`（`resolve_metabolism_anchor` / `touch_anchor_after_llm_call` / `maybe_run_metabolism`）
- head 再構築: `sea/head_pipeline/integration.py`（可視化は anchor を進めた model の (persona, model) snapshot のみ — §6-5）
- 結晶化 (W4 で episode 整列に世代交代): `sai_memory/arasuji/alignment.py`（整列計画）+ `executor.py`（チャンク実行）+ `bands.py`（あふれた行の上位要約への統合 (consolidation)）+ `entity_extractor` の同時実行。再実行しても安全な (冪等) claim は DB 記録テーブル `execution_ledger`（`saiverse/execution_ledger.py`）。詳細は [Chronicle](chronicle.md)
- 古い会話の圧縮 (eviction) の計画: `sea/eviction_plan.py`（純関数 `plan_eviction` — 残す量より古い側を、古い順に U ずつ分割して全部圧縮する。切り位置は pulse の境界に寄せる。**エピソード区切りで圧縮を止めることはせず**、末尾の U 未満の端数は次回へ残す。旧 episode 単位・二段構えは 2026-07-28 世代交代 — intent [`arasuji_levels.md`](../intent/arasuji_levels.md) §4）
- 提示コンテキストの圧縮区間と提示: `sea/session_window.py`（`SessionWindow` = anchor + 生ログ + 提示、`apply_folds` が digest 置き換え。`presented_raw` 印付きの区間は生のまま通す）。圧縮区間は `session_anchor.FOLDED_RANGES_JSON` に (persona, model) 単位で持つ
- 履歴の復元 (`window_refill`) の部品: `sea/window_refill.py`（純関数 `openable_folds_newest_first` / `merge_refill_fold`。展開ループ本体は `sea/session_lifecycle.py` の `_plan_window_refill` — intent [`arasuji_levels.md`](../intent/arasuji_levels.md) §15）
- Chronicle 生成範囲: 「今回圧縮 (eviction) する範囲そのもの」（`generate_chronicle(compile_groups=...)`）。圧縮 (eviction) する集合と Chronicle 生成する集合を一致させることが、下限「圧縮したものは必ず Chronicle 生成されている」の手続き上の保証
- Anchor 状態: `session_anchor` テーブル（1 行 = 1 (persona, model)）

## 関連概念

- [Session](session.md) — Metabolism が区切り直す対象
- [head](session.md) — Metabolism が再構築する安定領域
- [Chronicle](chronicle.md) / [Memopedia](memopedia.md) — 長期結晶化の中身
- [line / aspect](line.md) — scope が結晶化対象かどうかに効く

## 参照

- intent: [`cache_lifecycle_control.md`](../intent/cache_lifecycle_control.md)
- 地図: [`landscape.md`](../overview/landscape.md) §6
