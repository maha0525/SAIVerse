# Intent: Beat と ExecutionContext — SEA 実行基盤の一本化

**ステータス**: 実装中 (v0.2, 2026-07-17) — §6-1 ExecutionContext 導入 (挙動不変) 実装済み (77e81e6)。**§6-2 Beatロック+チェックポイント+main/META解体も実装済み (2026-07-17)**: `sea/beat_gate.py` (persona 単位 RLock + 最外周のみチェックポイント flush + Beat 境界の解放/再取得) + 取得点4系統 (run_meta_user / work_session / metabolism / gold_panning セッションクローズ) + spell ループの周境界結線 + PulseController 並列レーン意味論の解体。スレッドモデルの実測帰結は §3.4 末尾を参照。**§6-3a anchor/TTL/watchdog の行分離 + 実 model 書き込みも実装・検収済 (2026-07-17)**: 新テーブル `session_anchor` (PK=(PERSONA_ID, MODEL_KEY)) + 再実行しても安全な (冪等) backfill + 旧 `AI.METABOLISM_ANCHORS` 読み書き経路の撤去 + `touch_anchor_after_llm_call` の書き込み先を usage.model に (S1/S8 根治) + TTL watchdog 予約 key の `ttl:{persona}:{model}` 化 + ライフ終端 cancel の prefix 一括化 (`EventScheduler.cancel_prefix`)。**§6-3b head snapshot + last_notified の (persona, model) キー化も実装・検収済 (2026-07-17)**: 新テーブル `session_head_snapshot` (PK=(PERSONA_ID, MODEL_KEY)) + 再実行しても安全な (冪等) backfill (衝突は line='main' 優先→UPDATED_AT 最新) + in-memory キー・store 全経路の切替 + model_key を prepare_context 経由で head render まで運ぶ結線 (LLM node / work_session / gold_panning / keepalive)。**実装時の発見: 旧 line_head_snapshot の MODEL_KEY は全行 'default' に落ちていた実バグ** (integration.py が存在しない `persona.default_model` を引いていた) — フォールバックの正は `persona.model`、backfill は 'default' を ai.DEFAULT_MODEL へ解決して移行する。副産物として anchor-TTL 失効時の snapshot 再 capture が実ペルソナで初めて機能する。**§6-4 head 操作の内容型通知も実装・検収済 (2026-07-17)**: `sea/head_pipeline/notify.py` (通知本文 = `section.capture→render` の text そのもの = 「寸分たがわず」の構造保証、outbox 送信 kind="head.mutation_notify"、push 確定後に B を全 Session 行前進) + 4 section のツール成功点結線 (memory_write/delete/clip → core_memory・memopedia_index、memory_open/close → desk、life_purpose_set → life_purpose — META finalize 自動カバー、issue head_mutation_notification_gap 解消) + **S5/S3 修正**: 既存 backstop diff 通知 (world_state) を outbox 経由化し、B 前進を outbox durable 確定後に移設 (flush_diffs の advance=False 分離、送信失敗時は dirty 据え置きで次回再検出) + life_purpose diff ラベルへ render 断片同梱。**§6-5 Metabolism 二層分離も実装・検収済 (2026-07-17)**: Chronicle 生成の重複を防ぐ (冪等) claim (DB 記録 `execution_ledger` kind="metabolism.run"/"metabolism.run_track"、key=persona:提示コンテキスト末尾ID、全入口が合流する generate_chronicle 内で claim — M1 根治) + S2 ガード (generate_chronicle が status ok/disabled/failed/deferred を返し、anchor 退役は ok/disabled のみ。**非対話の確認スキップは disabled** = 自律 Pulse のみの persona を永久据え置きにしない設計判断。failed/deferred は watermark 超過が残るので次回自然再試行) + `history_manager.metabolism_anchor_message_id` 全廃 (prefix anchor は `state["_prefix_anchor_id"]` で call-local に運ぶ — 記憶監査第4片の根治。work_session の WORKER 実行中 main-line 誤 touch も同時に消滅) + 閾値/退役/発火判定の model 化 (maybe_run_metabolism は Pulse の実行 model の提示コンテキストだけ動かす) + 可視化 = model の節目 (on_metabolism は anchor を進めた model の snapshot だけ再 capture) + chronicle_index の件数ラベル diff 退役 (可視化は節目の構造交換が担保)。**§6-6a thread の push/pop 化も実装・検収済 (2026-07-17)**: PulseContext に thread スタック (`push_thread`/`pop_thread`/`unwind_threads`) + Stelis / subagent の切替を全経路これ経由に + **graph 実行の finally で入口深さへ巻き戻し** (例外/cancel で end ノード不達でも「Beat が終われば必ず親 thread へ戻る」= 不変条件6 を保証、S4 根治) + `active_state.json` の `pulse_scoped_parent` マーカーでクラッシュ孤児を起動時復旧 (復旧はペルソナ登録経路の opt-in — 使い捨て adapter が走行中 Stelis を誤って巻き戻さないガード処理) + `PulseContext.thread_id` (死に値) 廃止。設計決定: `active_state.json` は「排他制御下で一つずつ更新する状態記録」として存置 (Beat の排他制御（直列実行）下では保証された復元で実行属性の意味論が成立、読み取り経路の contextvar 化は追わない)。恒久切替 (thread_switch) はマーカーを自然に消す = クラッシュ復旧が恒久選択を打ち消さない。**§6-6b (Beat ロックの実行トークン化) は分離して後続へ** — 現状の劣化は軽微 (レガシー分岐で META の待ち最大1 Pulse、直列性は無傷) に対し、トークン伝播漏れ=デッドロック新設のリスクを持つため。材料は handoff §6 に記録済み。**§6-7 基準仕様改訂も完了 (2026-07-17)**: session.md の「line で head を分ける」残滓2箇所 / dynamic_state_sync.md の操作ラベル型・差分駆動前提 (改訂注記+3箇所) / concepts/metabolism.md の anchor 記述。統合工事の残 = §6-6b のみ。まはーレビュー 1 巡で全論点解決済み（知覚バッファ経由・常時通知・割り込みは Beat 境界待ち・Metabolism 閾値はモデル依存・未整理 section も包含）
**位置付け**: [`execution_ledger.md`](execution_ledger.md)（柱1）と対を成す SEA 側の工事。同じ場所（SEA runtime の実行単位）に住む 4 つの問題を、一度の掘り返しで解く。
**前提**: [`session.md`](session.md)（基準仕様: Session 粒度は (persona, model)。**本 intent は同 doc の「head は line×model」記述を改訂する**）/ [`cached_head_architecture.md`](cached_head_architecture.md) / [`dynamic_state_sync.md`](dynamic_state_sync.md)（B = A + Σ(events)。**本 intent は通知を操作ラベル型から内容型へ改める**）/ [`persona_cognition/line_tag_responsibility.md`](persona_cognition/line_tag_responsibility.md) §10 aspect
**監査対応**: SEA 監査 S1（実行 model 無視の Session/anchor 更新）・S4（Stelis thread 復元漏れ）・S8（anchor 並列 RMW）・S2/M1（Metabolism、DB 記録 `execution_ledger` と共同）/ issue [`head_mutation_notification_gap.md`](../issues/head_mutation_notification_gap.md)

---

## 1. 何を解くか — 同じ場所に住む 4 つの問題

1. **柱 2: Session の (persona, model) 基準仕様に実装が追いついていない**。head snapshot の物理キーに model が無く、anchor/TTL/Metabolism 提示コンテキストは `persona.model` 固定で、lightweight 呼び出しが standard のキャッシュ有効期限 (TTL) を誤って延長する（S1）。まはーの診断どおり「設計はフルキー、実装が途中で止まっていた」。
2. **柱 1 Phase 0 の実装点**: Beat ロック（記憶書き込みの persona 単位排他制御（直列実行）、execution_ledger §2.3）と execution_id の持ち回りを、SEA runtime のどこに置くか。
3. **S4**: active thread が persona 共有の可変ファイルで、Stelis 中断時に親へ戻らない。
4. **head 操作の通知の抜け**: 「本人の操作は通知不要」という単一提示コンテキスト前提が、line 隔離・model 分離で破れている（issue 参照。META の生きる目的書き換えは現行で内容不達）。

4 つとも根は同じ — **「今この実行が何者か」を持ち回るデータ構造が無く、各層が persona の可変属性から都度推測している**。

## 2. 中核概念

### 2.1 ExecutionContext — 実行の身分証

Beat の開始時に一度だけ解決し、以後すべての層が読むだけの不変のデータ構造。

```
ExecutionContext:
    persona_id      # 誰の実行か
    thread_id       # どの thread に記録するか (Stelis は push/pop、S4 の解)
    line_id         # main / sub / meta — 生ログの line_role の供給元
    aspect          # CONVERSATION / WORKER / AUTONOMOUS / META (§10 aspect)
    model_key       # aspect から導出した実行 model。Session の帰属先
    pulse_id        # 所属 Pulse
    execution_id    # DB 記録 (execution_ledger) の ID (柱1)。DB 記録に載らない軽量 Beat は None 可
```

- **解決は Beat 開始時に一度**。context 構築・LLM client 選択・使用量書き込み・anchor touch・Metabolism・記録のすべてが同じデータ構造から読む。`persona.model` の再推測、`history_manager` の persona 単一可変属性への後読みを全廃する。
- LLM 呼び出し後は実際の使用量記録の model と照合し、structured-output fallback 等で実行 model が変わった場合は**実 model 側の Session** に書き込む（S1 の「usage.model を無視して standard を touch」の根治）。
- thread_id は ExecutionContext の値が正で、Stelis はスタック的に push/pop する。graph の成功・例外・cancel すべての `finally` で親へ戻す（persona 共有ファイルは廃止または「起動時復元用の鏡」に格下げ）。

### 2.2 Beat — 型を持つ最小行動単位

execution_ledger §2.3 で定義した「チェックポイント（pending flush）→ コンテキスト読み → 1 回の生成 → 記録」の一続き。既存コードでは spell ループ 1 周が実体。本工事で初めて型（ExecutionContext を保持する実行単位）になる。

**2026-08-08 追記（まはーの設計決定）**: Beat 先頭のチェックポイントで**知覚バッファの消費**も併せて行う。従来「Pulse の頭で一回」だった知覚消費（perception_buffer §4.2）は「Beat の頭」へ精密化され、スペルが世界を変えた帰結（移動先の様子・入室通知の反映など）は次の Beat の頭で同じラウンドに流れ込む。詳細と動機は [perception_buffer.md](perception_buffer.md) §4.2 の改訂節。

- **persona 単位の Beat ロック**で排他制御（直列実行）する。main 会話・META 判断・自律・作業セッションの各 Beat は交互に挟まり、同時には走らない（不変条件: 記憶の一直線性）。
- PulseController の main/META 並行 submit は解体し、META lane は「main の Beat 境界で挟まる直列 Beat」になる。

## 3. 設計

### 3.1 Session の (persona, model) フルキー化

- **head snapshot**: 物理キーを `(persona_id, model_key)` にする（in-memory / DB とも）。既存行は記録済みの `MODEL_KEY` 列を新キーへ migration。
- **head のキーに line は含めない**（まはーの設計決定 2026-07-16）: line で head を分けると prefix cache の共用という head の存在意義が死ぬ。サブラインも同じ model なら同じ head を共有する。`session.md` の「設計上は line×model」記述はこの設計決定に合わせて改訂する。line 隔離で生じる情報格差は §3.3 の内容型通知が埋める。
- **anchor / TTL / token threshold**: `(persona_id, model_key)` の行へ正規化し、model 単位 upsert にする（S8 の JSON 全体 read-modify-write を廃止）。Beat の排他制御（直列実行）により並列競合自体も消えるが、構造として行単位を正とする。
  - **実装帰結（§6-3 設計 2026-07-17）**: (a) migration は PK 書き換え型の全書換ではなく**新テーブル + 再実行しても安全な (冪等) backfill + 旧読み取り経路の廃止**（note→theme 移行の先例。全書換は Windows のファイルハンドル risk があり、追加系パスで表現できる）。(b) 書き込み先 model の正は **usage.model（実際に応答した model、`UsageInfo.model`）** — ExecutionContext.model_key は「宣言」であり、structured-output fallback 等で実行 model が変わった場合も usage が真実を運ぶ（§2.1 の「実 model 側の Session に書き込む」の実装形）。
- **TTL/keep-alive watchdog の予約キー**にも model を含め、Session ごとに独立監視する。
- **diff 通知の既読状態（last_notified）**も `(persona_id, model_key)` で分離する — 各 Session が「自分がまだ知らない変化」を独立に受け取るため。
- **システム通知の合言葉（2026-10-28 追記）**: `session_head_snapshot` には `PASSPHRASE` 列があり、システム通知の合言葉を持つ（[system_notice_delivery.md](system_notice_delivery.md) 不変条件 3）。合言葉は head の作り直し（`HeadPipeline.capture_all`）のたびにランダムに生成し直し、一部の Section だけを再取得する経路（`recapture_missing` など）では同じ値を引き継ぐ。つまり合言葉の有効期限は snapshot と同じで、再起動を跨いで head が生きる限り同じ値が続く。合言葉を保存してよいのはこの列だけ。列ができる前の行（NULL）を読み込んだときは head を作り直す。

### 3.2 Metabolism の二層分離 — Chronicle 生成は persona に一度、退役は model ごと

- **Chronicle 生成**: persona 共有の処理。重複実行を防ぐ (冪等) キー `(metabolism.run, persona:提示コンテキスト)` で DB 記録 (`execution_ledger`) に claim し、全入口（各 model の Metabolism・手動整理・API）が同じ排他を通る（M1 の解）。※ session close の入口は 2026-08-24 に撤去された（[gold_panning.md](gold_panning.md) §3.6）。
- **退役（anchor 前進）**: model ごと。自 model の提示コンテキストが節目を迎えた時だけ、**退役範囲の Chronicle 生成が済んでいることを確認してから** anchor を進める（S2 の解 — Chronicle 生成失敗時は据え置いて次回再試行）。
- **可視化は model の節目ごと**: 各 model のコンテキストに入る Chronicle 集合は、その model の anchor 更新時に確定する。他 model の Chronicle 生成で新しい Chronicle ができても、自分の節目までは prefix に入れない（prefix cache 保護）。提示コンテキストが生ログでカバーしている間は情報欠落はなく、退役の瞬間に退役分の Chronicle が入れ替わりに見える。
- **Metabolism の閾値（watermark / token threshold）はモデル依存**（まはー確認 2026-07-16）: standard/lightweight という区別ではなく、実行 model のモデル設定（context_length 等）から導出する。各 Session は自分の model の閾値で自分の提示コンテキストを管理する。→ **2026-07-25 上書き** ([chronicle_eviction.md](chronicle_eviction.md) §4): 既定値は**全モデル一律・文字数の 3 段階の閾値** (低4万/目標6万/高12万) に改訂 — モデルごとにバラバラな数値・単位が切り分けの混乱の元だったため。置き場所は従来どおりモデルファイル (ユーザー設定可) で、「各 Session が自分の閾値で自分の提示コンテキストを管理する」構造は不変。上限閾値 (high) が未設定なら `token_triggered` のみで発火。→ **2026-09-04 再改訂**: 下限閾値を廃止し 2 段階の閾値 (残す量4万・上限12万) へ ([chronicle_eviction.md](chronicle_eviction.md) §4)。
- `history_manager.metabolism_anchor_message_id`（persona 単一可変属性）は廃止し、ExecutionContext 経由で解決した model 別 anchor を使う。TTL 失効時の minimal load 後に旧 anchor を touch する事故（記憶監査第 4 片）も、call-local に「今回組成した prefix の anchor」を渡すことで消す。

### 3.3 head 操作の内容型通知（issue `head_mutation_notification_gap` の解）

#### Memopedia の通知範囲の改訂 (2026-10-18)

1ページの作成・追記・削除は、そのページの参照・タイトル・概要だけを知らせる。
全索引の常時表示と、その Metabolism までの凍結は維持する。以下の旧設計決定の
「render 同一断片」は Memopedia について**対象ページの項目**を指し、セクション
全体を再送する意味にはしない。項目の描画は head と通知で共用する。

対象は保存する本人と、同じ本人の全モデルの Session。書き込み側が成功した
ページの ID を渡し、通知側はその ID だけを読む。失敗・同名ページの作成拒否は
通知しない。索引表示が無効の場合は従来どおり通知しない。

通知の経路はツール成功 → outbox → 知覚バッファ → 次の消費 → 提示とする。
異なるページの通知は集約で落とさず、同じページの続く変更だけを最新にまとめる。
ページ別の通知でセクション全体を既読にしてはいけない。通知済みページの状態を
各モデルの既読基準へ合成し、未通知の UI 編集等は既存の差分検出で拾えるまま残す。
メモリ上のモデルと保存先だけにあるモデルで同じ合成を行い、再起動も検証する。

検証は合成ページを持つ隔離 DB を用い、数百件の索引表示を有効にしたまま、
実際の memory_write / memory_delete、DB 記録 (execution_ledger) による送信、知覚の消費・集約、モデル切替と
再読込まで通す。本番ペルソナや既存通知の書換えは検証に用いない。

経緯: eris_city_a の Jev 作成通知 (14:53) が685件・41,592文字の全索引を含み、
18:41 の会話で消費された。通知範囲を全セクションにした実装が原因で、移動は
発生源ではなかった。まはーの修正依頼により、上記のページ単位へ改訂する。

実装・隔離検証済み (2026-10-18): `memory_write` / `memory_delete` の成功側から
変更ページ ID を渡し、通知ではその項目のみを取得・描画する。ページ別集約と
既読状態の合成を、未ロードのモデルを含めて保存する。
`test_memopedia_mutation_notifications.py` は684件の既存索引を残して1件を作成し、
保存 → 実 outbox ハンドラ → 実知覚バッファ → 集約 → 消費バッチの確定文面まで
対象項目だけが届くことを検証する。複数件・同一ページの追記/削除・同名拒否・
索引無効・送信失敗・未通知の別ページの編集・モデル切替/再読込も検証した。
既存の通知・head・Atlas・提示データの短縮 (reduce_presentation) を含む7ファイルで287件と3 subtestsが成功。
変更 Python の ruff、差分の空白検査、進行中タスク記録テーブルの検査も成功した。
反映は SAIVerse の再起動から。次の通常利用で生成される新しい通知をログで見る。

PR 準備 (2026-10-18): まはーの依頼で develop 向けの PR にまとめる。現在の次の
一手は PR の確認・取り込みで、その後に再起動後の新しい保存通知を確認する。
更新前の作業記録テーブル行を以下に保存する。

```text
| 🟣 検証待ち | Memopedia の保存通知に全索引が入る | 保存・追記・削除の通知を変更ページだけにする修正と隔離検証は完了。次 = SAIVerse の再起動後、通常の保存で作られる新しい通知に変更ページだけが含まれることをログで確認する。 | 次の通常起動・保存 → 私 (ログ確認) | [beat_execution_context.md §3.3](../intent/beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解) | 2026-10-18 |
```

PR 公開 (2026-10-18): [SAIVerse PR #406](https://github.com/maha0525/SAIVerse/pull/406) を
最新 develop から作成した。実際のPRブランチでも287件と3 subtestsが成功し、
ruff・記録テーブル検査・差分検査を通した。次はPRを確認してdevelopへ取り込み、
再起動後の新しい通常保存通知を確認する。PR番号を結ぶ前の記録テーブル行:

```text
| 🟣 検証待ち | Memopedia の保存通知に全索引が入る | 修正と隔離検証は完了。次 = PR を確認して develop に取り込み、再起動後に作られる新しい保存通知をログで確認する。 | まはー (PR 確認) → 私 (ログ確認) | [beat_execution_context.md §3.3](../intent/beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解) | 2026-10-18 |
```

レビュー対応 (2026-10-18): [同秒本文編集の指摘](https://github.com/maha0525/SAIVerse/pull/406#discussion_r4306948478) を再現し修正した。
タイトル・概要・秒精度時刻だけの比較では、通知後にUIで本文だけを編集した状態が
通知済みの状態と一致していた。保存通知と差分検出で最新の編集履歴IDを読み、
既読の保存値へ含める。履歴は記録順 (rowid) で選び、同秒のIDを時刻やUUID順で
並べない。既知のページの編集IDが変われば、秒整数の更新時刻が基準以下でも
更新として通知する。直近の全差分通知後の再編集も比較対象に含める。

時刻を同一秒へ固定し、実際のUI更新ハンドラで本文だけを変更する回帰を追加した。
通常の既読時刻と同秒の既読時刻の2条件が修正前には失敗し、修正後に成功した。
未ロードのモデル・再読込・同秒の再編集・変更のない再確認も含めて検証し、
関連7ファイルで289件と3 subtestsが成功。変更Pythonのruffと記録テーブル・差分検査も成功した。
次はPRの修正差分の確認・取り込みで、その後の通常利用の通知を確認する。更新前の記録テーブル行:

```text
| 🟣 検証待ち | Memopedia の保存通知に全索引が入る | 修正と隔離検証は完了。次 = PR #406 を確認して develop に取り込み、再起動後に作られる新しい保存通知をログで確認する。 | まはー (PR 確認) → 私 (ログ確認) | [PR #406](https://github.com/maha0525/SAIVerse/pull/406) / [beat_execution_context.md §3.3](../intent/beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解) | 2026-10-18 |
```

再レビュー対応 (2026-10-18): [既読ページの蓄積の指摘](https://github.com/maha0525/SAIVerse/pull/406#discussion_r4307341392)
を再現した。ツール通知済みのページだけが見つかる走査では、通知ラベルが出ないため
全体の基準時刻もページ別既読も更新されず、変更ページ数に応じて前回状態のキャッシュが増え続けていた。

未通知差分ゼロの走査を機に、未ロードの保存行も含めた各モデルの未通知差分を
それぞれ確認し、差分ゼロだったモデルの既読を圧縮・保存する。
全差分を送信した後も同じ圧縮を使う。時刻基準は走査開始の一秒前まで進め、
その境界以降の版だけを保持する。同秒の本文編集を編集IDで見分ける前回の修正は維持する。
ページ別通知だけでは全体の基準を進めず、走査失敗と read-only preview でも圧縮しない。
新しい差分がある時の既読前進は、従来通り outbox の確定後に行う。

連続保存と差分ゼロの backstop、全差分の送信後の回収、モデル間の独立性、保存後の
再読込、同秒の編集・再編集、実プレビュー、走査中の更新と走査失敗、回収後の送信失敗を
合成データで検証した。最終版の機能テスト21件と関連9ファイル335件、
計356件と3 subtestsが成功。ruff・記録テーブル検査・差分検査も通した。更新前の記録テーブル行:

```text
| 🟣 検証待ち | Memopedia の保存通知に全索引が入る | レビューで指摘された同秒の本文編集の見逃しを修正し、隔離検証も完了。次 = PR #406 の修正差分を確認して develop に取り込み、再起動後に作られる新しい保存通知をログで確認する。 | まはー (修正差分の確認) → 私 (ログ確認) | [PR #406](https://github.com/maha0525/SAIVerse/pull/406) / [beat_execution_context.md §3.3](../intent/beat_execution_context.md#33-head-操作の内容型通知issue-head_mutation_notification_gap-の解) | 2026-10-18 |
```

> **head の元データへの操作は、常に、その persona の全 Session 提示コンテキストへ「head に入るときと同一の render 断片」を内容型通知として送信する。**

- **内容忠実性の構造的保証**: 通知本文は section の render と同一の関数から生成する。Memopedia は対象ページの項目描画、それ以外はセクション描画を共用する。「head で見える内容」と「tail 通知で届く内容」の文面を別々に書かない（書き分けた瞬間からドリフトが始まる）。
- **通知要否の判定は持たない — 常に通知する**（まはーの設計決定 2026-07-16）: 「読み手の提示コンテキストに操作の生ログが残るか」という判定は作らない。main 以外の line での操作は、操作した本人にも結局通知が届く — そのペルソナ体験を判定ロジックで完璧に対策しきれない以上、無理に効率化しない。安全と単純を優先する。main line で撃った直後は spell 結果の生ログと通知が二重に見えるが、これも引き受ける。
- **操作起点の push 型**: 判定を持たないため、通知は snapshot 差分の検出（flush_diffs）に依存せず、**操作したツール（memory_write / memory_open / life_purpose_set 等）が成功時に自分で発行**する（execution の副作用の一つとして outbox へ）。snapshot 差分比較は、ツールを経由しない変化（ユーザーの UI 編集・migration 等）を拾う backstop に退く。
- **送信経路は「outbox → 知覚バッファ → tail」の二段**（まはー確認 2026-07-16）: outbox は到達保証の層（world DB、柱 1）、知覚バッファ（`push_perception` / adapter の durable buffer）はペルソナの知覚の入口という既存の基準仕様で、既存 diff 通知もここを通っている。本通知も同じ入口を通す。S5（知覚バッファの flush 失敗で全消失）・S3（送信前の last_notified 前進）の修正と同一経路がまとめて堅牢化される。通知の既読状態（last_notified）は (persona, model) 分離 — フルキー化の一部。
- 対象 section: コア記憶・机・生きる目的・Memopedia 目次（opt-in 時）・**memory_weave・chronicle_index**（旧 Phase 3 積み残しの diff 未整理も本工事で解消する。まはーの設計決定:「後に残してもあんま良いこと無い。結局全部やる作業なんだから分かってる時点で潰す」）。先例は visual_context（2026-07-09 の「中身ごと届ける」改修）と building（system_prompt 全文同梱）。
- **実装帰結（§6-4 設計 2026-07-17）**: (a) 操作起点 push の対象は tool 書き込み経路がある 4 section（core_memory / desk / life_purpose / memopedia_index）。**memory_weave / chronicle_index は書き手がシステムの Chronicle 生成のみ**（tool 書き込み経路が存在しない）ため、その内容型可視化と diff 整理は §3.2 の「可視化は model の節目」と一体で **§6-5 で扱う**。(b) 通知本文の構造保証は「操作後に `section.capture(ctx)` → `section.render(snapshot)` を呼んだ text」— render は snapshot のみに依存（DB 非参照）するため、head 本体の凍結を破らずに寸分たがわぬ断片が得られる。(c) 二重通知の防止は diff の削除でなく **push 確定後に last_notified (B) を該当 section だけ全 Session 行で前進** — 知覚バッファ→SAIMemory は persona 共有の履歴ストリームで push は全 Session の提示コンテキストに届くため。tool 外の変化（UI 編集・migration）は backstop diff が引き続き拾う。
- head 本体の凍結（`refresh_on_events` 空 = Metabolism まで再 capture しない）は**変えない**。凍結は cache 経済の意図された設計であり、欠けていたのは凍結を補う通知の側。

### 3.4 Beat ロックとチェックポイントの配置

- Beat ロックの取得点 = PulseController が Beat を開始する位置。取得直後に execution_ledger のチェックポイント（pending flush）を実行する。
- ロックの解放は Beat の記録書き込み完了後（例外・cancel 時も `finally` で解放）。
- 作業セッション（WORKER）の連続 Beat は、Beat 境界ごとにロックを解放・再取得する。会話 Beat が間に挟まれることを設計上許可する（「作業中に話しかけたら応答」の土台）。
- **ユーザー割り込みも Beat 境界で効く**（まはーの設計決定 2026-07-16）: 実行中の Beat は課金と生成が進んでいる可能性があるため、割り込みで中断せず完了を待つ。cancel 要求は Beat 境界で評価し、次の Beat を開始しない形で効かせる。「実行中の Beat を即時中断して応答させる」明示操作は将来オプションとして残す（本工事では作らない）。
- **Beat ロックは再入可能（RLock）**（実装調査の帰結 2026-07-16）: spell は `run_playbook` 等で WORKER 子ラインを**同期実行**し、子が親より先に記録を書く既存構造がある。子ラインの生成・記録は親 Beat の実行スタック内で走るため、「親の排他制御範囲を継承する」と定義する — 同一実行スタック内の子は別 Beat ではなく親 Beat の一部であり、記憶の一直線性（子の記録も直前の記録を踏まえる）は保たれる。ロック競合の対象は**別の実行スタック**（別 Pulse / META / schedule 発火）だけ。
- **スレッドモデルの実測帰結（§6-2 実装時 2026-07-17）**: RLock はスレッド束縛なので、Beat 境界（`boundary`）の解放は「取得スレッド＝実行スレッド」のときだけ有効。実測では **主要経路はすべて同一スレッド** — チャットは `backend_worker` 専用スレッド → `asyncio.run` 直呼び → async ノード（`lg_llm_node`）はそのループスレッドで走る（LangGraph の sync ノードは executor に逃げるが、本体ノードは async）。work_session / EventScheduler / alert observer 経路も同様。**例外は「呼び出し元に running loop がある」レガシー分岐**（`runtime_graph.py` の executor 退避）で、そこでは boundary が no-op になり META の待ちが最大 1 Pulse に劣化する（直列性・チェックポイントは無傷）。逆に spell ツールの executor スレッドから走る**子ラインの boundary が no-op になるのは正しい保護**（子が親のロックを手放さない）。ロック所有をスレッドでなく実行トークン（ExecutionContext）に付け替える恒久化は §6-6（thread の ExecutionContext 化）と同じ配管なので、そこで扱う。
- **PulseContext.thread_id は廃止対象**（実装調査の帰結）: 生成時に一度だけ解決され Stelis 切替を反映しない「死んだ値」であることが判明。thread の正は ExecutionContext（Beat 時点の解決値）へ移す。

## 4. 不変条件

1. **実行の身分は一度だけ解決する** — Beat 内のどの層も ExecutionContext を読み、persona の可変属性から model/thread/line を再推測しない。
2. **書き込みは実 model へ** — anchor・TTL・使用量・token threshold の更新先は、実際に応答した model の Session。呼んでいない model の Session 状態を動かさない。
3. **head は (persona, model) に一つ** — 用途・line で出し分けない（[[feedback_head_fixed_per_persona_model_no_gating]] と同じ根）。
4. **head 操作は常に内容ごと届く** — Memopedia は変更ページの項目、それ以外はセクションの render 同一断片を、判定なしで全 Session 提示コンテキストへ。「head に入ったときに見える内容と寸分たがわず同じ内容」（まはー 2026-07-16）。経路は outbox → 知覚バッファ → tail。
5. **Chronicle 生成は persona に一度、退役・可視化は model の節目に** — どの model も「自分の anchor 以前は Chronicle 生成済み」が常に成立する。
6. **thread は実行の属性** — persona のグローバル可変状態ではない。Beat が終われば必ず親 thread へ戻る。

## 5. 責任分界

| 項目 | 決める者 |
|---|---|
| ExecutionContext の解決（aspect→model 導出含む） | **基盤**（Beat 開始点で一度） |
| head のキー・凍結・再 capture のタイミング | **基盤**（(persona, model) + Metabolism 時のみ） |
| 通知要否 | **判定なし・常に通知**（まはーの設計決定。基盤は送信だけを保証する） |
| 通知の本文 | **各 section**（render と同一関数から。基盤は運ぶだけ） |
| Chronicle をいつ・どの範囲で生成するか | **基盤**（未生成範囲 + DB 記録 `execution_ledger` での重複を防ぐ (冪等) claim） |
| どの model の提示コンテキストをいつ圧縮するか | **基盤**（各 model の閾値。ペルソナの意志は関与しない） |

## 6. 移行手順（execution_ledger の Phase 0〜1 と交互に進む）

1. **ExecutionContext 導入**: 型と解決点を作り、既存の暗黙推測箇所（LLM 選択・anchor touch・使用量書き込み・history 読み書き）をこのデータ構造経由に置換。この段階では挙動不変（解決結果は従来と同じ値）。
2. **Beat ロック + チェックポイント**（execution_ledger Phase 0 と同時）: main/META 並行 submit の解体を含む。
3. **head/anchor/TTL/last_notified の (persona, model) キー化 + migration**。
4. **head 操作の内容型通知**（issue の解消。META の生きる目的・コア記憶・机から）。
5. **Metabolism 二層分離**（DB 記録 `execution_ledger` での重複を防ぐ (冪等) claim と接続。S2/M1 を同時に閉じる）。
6. **thread の ExecutionContext 化**（Stelis push/pop、S4）。
7. `session.md` / `dynamic_state_sync.md` の基準仕様改訂を同じ wave で行う。

## 7. 引き受ける歪み

1. **META 判断のレイテンシ** — main と並行できなくなるため、会話の Beat が続く間はメタ判断が Beat 境界を待つ（最大 1 Beat）。判断の即時性より記憶の一直線性を優先する（まはーの設計決定）。
2. **通知の重複ノイズ** — 常時通知のため、操作した本人の提示コンテキストにも通知が届く（main line で撃った直後は spell 結果の生ログと二重に見える）。判定ロジックの複雑さより、欠落の無さと単純さを取った（まはーの設計決定）。
3. **migration の一回コスト** — head snapshot / anchor の物理キー変更。既存データは MODEL_KEY 記録から機械的に移行できる見込み。
4. **lightweight Session の新規コスト** — いままで「存在しなかった」lightweight 側の head capture・anchor 管理が実際に走るようになる。capture は Metabolism 時のみなので増分は小さい見込みだが、Phase 実装時に計測する。
5. **割り込みの即時性** — 実行中の Beat は割り込みでも完了まで待つ（課金と生成の保護）。体感の即応性は「次の Beat を開始しない」ことで確保し、即時中断は将来の明示操作に譲る。

## 8. 未確定・レビュー待ち

なし（v0.2 で全点解決）。

解決済み（v0.2、まはーレビュー 1 巡 2026-07-16）:

1. ~~ストリーミング応答中の割り込みと Beat ロック~~ → 実行中の Beat は完了を待つ（お金をかけて動いている可能性があるため）。cancel は Beat 境界で評価。「中断してすぐ応答させる」操作は将来オプション（§3.4）
2. ~~通知要否判定の単純化~~ → **判定なし・常に通知**。ペルソナ体験（自分の操作の通知が届く）を判定で対策しきれない以上、無理に効率化しない。操作起点の push 型へ（§3.3）
3. ~~lightweight Session の Metabolism 閾値~~ → 普通にモデル依存。実行 model のモデル設定から導出（§3.2）
4. ~~memory_weave / chronicle_index の diff 未整理~~ → 本工事に含める。「後に残してもあんま良いこと無い。結局全部やる作業なんだから分かってる時点で潰す」（§3.3）

## 経緯: Beat/ExecutionContext (SEA実行基盤の一本化) (2026-08-04 in_flight 記録テーブルより移送)

> 記録テーブルの構造再設計 (次アクション欄=前向きのみ) に伴い、それまでテーブルのセルに積もっていた経緯の全文をここへ移した。時系列の生の堆積であり、整理はしていない。

DB 記録 (execution_ledger) と対を成すSEA側の統合工事。
**intent v0.2=まはーレビュー1巡で全論点解決(2026-07-16)**: 通知は判定なし常時+操作起点push型+経路はoutbox→知覚バッファ→tail / 割り込みはBeat境界待ち(課金保護、即時中断は将来の明示操作) / Metabolism閾値はモデル依存 / memory_weave・chronicle_index未整理も本工事に包含。
同じ場所に住む4問題を一度に解く: 柱2(Session (persona,model)基準仕様への実装追従=headキー/anchor/TTL/last_notifiedのフルキー化+実model書き込み)/柱1 Phase 0の実装点(Beatロック+チェックポイントの配置)/S4(threadのExecutionContext化・Stelis push/pop)/head操作の内容型通知(issue解消: renderと同一関数から生成し「寸分たがわず」を構造保証、際どければ通知側に寄せる、outbox送信)。
**Metabolism二層分離**=Chronicle生成はpersonaに一度(execution_ledgerの重複を防ぐ(冪等)claim=M1)・退役はmodelごと・可視化はmodelの節目(prefixキャッシュ保護、S2も同時に閉じる)。
中核=ExecutionContext(persona/thread/line/aspect/model/pulse_id/execution_id、Beat開始時に一度解決・再推測禁止)。
headキーにlineは含めない(キャッシュ共用の思想、session.md改訂)。
**§6-1 ExecutionContext導入=実装・検収済(2026-07-16、コミット77e81e6)**: 型+resolve+select_llm_clientの(client,model)化+結線4箇所(LLM node/work_session/gold_panning/keepalive)、挙動不変を全体スイート2474 passedで確認。
事前調査の副産物=Beatロック再入(RLock)の設計決定・PulseContext.thread_id死に値の発見をintentへ反映。
**§6-2 Beatロック+チェックポイント+main/META解体=実装・検収済(2026-07-17)**: sea/beat_gate.py(persona単位RLock+最外周のみチェックポイントflush+境界の解放/再取得)+取得点4系統(run_meta_user/work_session/metabolism/gold_panningクローズ)+spellループ周境界+周間cancel評価点+PulseController並列レーン意味論の解体+回帰17件。
スレッドモデル実測=主要経路は同一スレッドでboundary有効、running-loopレガシー分岐のみ挟み込み劣化(直列性は無傷、恒久化は§6-6のトークン化で)。
**§6-3a anchor行分離+実model書き込み=実装・検収済(2026-07-17)**: session_anchorテーブル(PK=(persona,model))+再実行安全な(冪等)backfill+旧METABOLISM_ANCHORS経路撤去+usage.model書き込み(S1/S8根治)+watchdog予約key model化+ライフ終端cancelのprefix一括化。
**§6-3b head snapshot+last_notifiedキー化=実装・検収済(2026-07-17)**: session_head_snapshotテーブル(PK=(persona,model))+再実行安全な(冪等)backfill(衝突はline='main'優先→UPDATED_AT最新)+in-memory/store全経路切替+model_keyのprepare_context結線。
発見バグ=旧MODEL_KEY全行'default'(存在しないpersona.default_model参照)→persona.model修正でanchor-TTL再captureが初めて機能。
**§6-4 内容型通知=実装・検収済(2026-07-17)**: sea/head_pipeline/notify.py(本文=capture→renderのtextそのもの+outbox送信+B全Session行前進)+4sectionツール結線(META finalize自動カバー=issue head_mutation_notification_gap解消・実機検証待ち)+S5/S3修正(backstop diff通知のoutbox化+B前進を送信確定後へ)。
**§6-5 Metabolism二層分離=実装・検収済(2026-07-17)**: Chronicle生成の重複を防ぐ(冪等)claim(DB記録 execution_ledger kind=metabolism.run、key=persona:提示コンテキスト末尾ID — M1根治)+S2ガード(statusベース、anchor退役はok/disabledのみ・failedは据え置き自然再試行)+metabolism_anchor_message_id全廃(call-local化=記憶監査第4片根治)+閾値/退役/可視化のmodel化+chronicle_index件数ラベルdiff退役。
**§6-6a thread push/pop化=実装・検収済(2026-07-17)**: PulseContextのthreadスタック+graph finallyで入口深さへ巻き戻し(例外/cancelでもStelis親復元=S4根治)+pulse_scoped_parentマーカーでクラッシュ孤児の起動時復旧(登録経路opt-in)+PulseContext.thread_id死に値廃止。
**§6-7 基準仕様改訂=完了(2026-07-17)**: session.md/dynamic_state_sync.md/concepts-metabolism.mdを実装に同期。
残: §6-6b Beatロックのトークン化(分離の設計決定=劣化軽微vs デッドロックリスク、材料はhandoff §6) → 全wave完了後にgen_reference_docs一括再実行
