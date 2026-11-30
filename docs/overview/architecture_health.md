# SAIVerse 構造監査レポート

> **ステータス**: v2.0 (2026-11-29 再監査)。v1.0 は 2026-07-06。
> **対象読者**: まはー本人と、メティス (将来のセッションを含む)。
> **目的**: リポジトリ全体について「次にここを触る人が事故を起こしやすい構造」を棚卸しし、CLAUDE.md の Continuous Refactoring 節に書かれている「ついで直し」と「触る前の準備リファクタ」を判断するときの下敷きにする。
> **使い方**: あるサブシステムに大きい変更を入れる前に、§4 の表から該当する指摘事項 (§3) を開く。全面リファクタの計画書では**ない** (§9)。
> **対象のコミット**: develop `fb42903b` (2026-11-29)。行番号はすべてこの時点のもの。
> **関係する別の監査**: [`docs/audits/2026-09-26_safety_layer_bloat/README.md`](../audits/2026-09-26_safety_layer_bloat/README.md) は「レビューの往復で積もった、余分な防御の層」を扱う。本書は構造 (巨大な関数、同じ規則の複製、使われていないコード、下の層から上の層への import) を扱う。重なる指摘事項には、その監査の節番号を添えた。
> **確認の印**: 各指摘事項に「確認済み」か「報告のみ」を付けた。「確認済み」は、メティスが該当の行を開くか、`git grep` で数えて確かめたもの。「報告のみ」は、読み取り専用のサブエージェント (9 体) の報告で、メティスは確かめていないもの。**「報告のみ」の指摘事項に着手するときは、先に現場の行を読み直すこと。**

---

## 1. 総合評価

**結論: 全体の作りは健全なままだが、規模が約 3 倍になり、前回「次に触る前に分割を」と書いた三箇所が、分割されないまま大きくなった。そして今回いちばん重いのは行数ではなく、「同じ規則が複数の場所に手で複製されていて、片方だけ直されて食い違う」箇所が多いことである。**

良い面は数字に出ている。行数が 3 倍になっても、lint (ruff) の指摘は 10 件から 0 件に減り、「後で直す」と書いたコメント (TODO / FIXME) は 1 件のまま増えていない。直すべき課題を見つけたら `docs/issues/` に書く運用も続いている (未解決 216 件、解決済み 125 件)。

気になる点は次の五つである。この五つは §3 の指摘事項の束ね方でもある。

1. **前回の最優先の三箇所が、どれも大きくなった。** LLM の呼び出しを実行する関数は、1,616 行から 2,186 行になった。この関数は、`sea/runtime_llm.py` の `lg_llm_node` の中で定義された内側の関数 `node` (クロージャ) である。記憶の節目を扱う処理は、前回の直し方の案のとおり `SEARuntime` から `SessionLifecycle` へ移されたが、移した先が 113 メソッド・7,433 行の一つのクラスになった。チャット画面 (`frontend/src/app/page.tsx`) は 3,092 行から 4,992 行になった。(§3.1、§3.2、§3.4)
2. **同じ規則が複数の場所に手で複製されている箇所が、少なくとも 27 種類ある。** そのうち 10 種類以上で、複製同士が既に食い違っている。たとえば、あらすじ (Chronicle) の再生成ボタンから呼ばれる処理だけで、ペルソナごとの記憶整理用モデルの設定が読まれていない。(§3.9)
3. **v0.4 で自律行動 (時間割と判断点) を動かし始めるまで一度も実行されないコードが、概算で 1.3〜1.5 万行ある。** 時間割はペルソナの一日の予定の表で、判断点は、自律行動で、いま何をするかを LLM に判断させる、決まった場面である。止めている仕組みは定数一つにまとまっていて健全だが、止まっている側のコードは、実際には実行されないまま、周りの変更に合わせて直し続ける必要がある。(§3.10)
4. **テストの共通の仕組みに、本番のデータのフォルダから切り離す仕組みが無い。** 本番のデータのフォルダ (`~/.saiverse`) を避ける処理は、テストごとに一つずつ書かれている。そして pytest を実行すると `test_fixtures/test_api.py` もテストとして集められ、テスト用に切り離した環境 (CLAUDE.md の Isolated test environment。ポート 18000 で動き、本番とは別のデータのフォルダを使う) のバックエンドが動いていると、ペルソナへ実際に発言が送られる。(§3.11)
5. **文書が実際のコードとずれている箇所が増えた。** `docs/overview/landscape.md` §9 (死んだ概念) と CLAUDE.md に、もう無いものを「ある」と書いた行と、まだ動いているものを「未使用」と書いた行がある。(§3.16)

着手の順番についての私 (メティス) の考えは §8 に書いた。

---

## 2. 自動計測

計測方法: git 管理下の `.py` を AST で解析した (ファイルと関数の行数、クラスのメソッド数、パッケージ間の import、関数内 import、`except Exception`、3 引数の `getattr`)。frontend は `wc -l`。

### 2.1 全体の規模

| 観点 | 前回 (2026-07-06) | 今回 (2026-11-29) |
|---|---|---|
| Python のファイル数と行数 | 614 ファイル、約 17.8 万行 | 1,064 ファイル、約 53.0 万行 |
| うちテスト以外 (`tests/` `test_fixtures/` `docs/` `experiments/` を除く) | (未計測) | 561 ファイル、約 28.5 万行 |
| `tests/` | 129 ファイル | 465 ファイル、約 23.6 万行 |
| frontend の TS / TSX | 約 3.1 万行 | 約 5.0 万行 (ほかに CSS が約 3.2 万行) |
| 120 行を超える関数 | 111 個 | 263 個 (うち 300 行を超えるもの 40 個) |
| ruff の指摘 | 10 件 | 0 件 |
| TODO / FIXME / HACK のコメント | 1 件 | 1 件 |
| BOM 付きのソース | 8 ファイル | 9 ファイル |
| `docs/issues/` の未解決 | 66 件 | 216 件 (ほかに `archive/` に 125 件) |
| 一つの import 循環に入っているパッケージ | 13 | 14 (`discord_gateway` が加わった) |

### 2.2 大きいファイル

| ファイル | 前回 | 今回 | 指摘事項 |
|---|---|---|---|
| `sea/runtime_llm.py` | 3,781 | 7,931 | §3.1 |
| `sea/session_lifecycle.py` | (無かった) | 7,821 | §3.2 |
| `saiverse/day_plan.py` | (未計測) | 5,355 | §3.10 |
| `sea/sluice.py` | (未計測) | 5,308 | §3.9 の表 |
| `saiverse_memory/persona_pack/importer.py` | (未計測) | 5,061 | 健全 (§7) |
| `frontend/src/app/page.tsx` | 3,092 | 4,992 | §3.4 |
| `scripts/update_engine.py` | (未計測) | 4,675 | §3.12 |
| `database/system_notice_migration.py` | (無かった) | 4,432 | §3.12 |
| `saiverse_memory/adapter.py` | 2,087 | 3,700 | §3.7 |
| `llm_clients/gemini.py` | 2,116 | 3,393 | §3.14 |
| `sai_memory/memory/storage.py` | (未計測) | 3,233 | §3.15 |
| `tools/mcp_client.py` | 2,063 | 3,070 | §3.14 |
| `sea/runtime.py` | 2,888 | 2,945 | §3.2 |
| `saiverse/saiverse_manager.py` | 2,455 | 2,189 | §3.5 |
| `api/routes/config.py` | (未計測) | 2,031 | §3.13 |

### 2.3 大きい関数

| 行数 | 場所 | 関数 | 前回 |
|---|---|---|---|
| 2,186 | `sea/runtime_llm.py:5722` | `lg_llm_node` の内側の関数 `node` | 1,616 |
| 1,468 | `sea/runtime_llm.py:3669` | `_run_spell_loop` | 529 |
| 1,248 | `sea/session_lifecycle.py:6289` | `SessionLifecycle.generate_chronicle` | 262 |
| 663 | `sai_memory/unified_recall.py:799` | `unified_recall` | — |
| 611 | `llm_clients/gemini.py:2145` | `GeminiClient._generate_impl` | 538 |
| 560 | `sea/work_session.py:151` | `run_work_session` | — |
| 492 | `main.py:266` | `main` | — |
| 492 | `sea/runtime_graph.py:46` | `compile_with_langgraph` | — |
| 485 | `sea/session_lifecycle.py:5251` | `SessionLifecycle._run_metabolism_locked` | — |
| 360 | `saiverse/saiverse_manager.py:83` | `SAIVerseManager.__init__` | 391 |

### 2.4 パッケージの間の import

主要 14 パッケージが一つの循環に入っている。

```
api <-> builtin_data <-> database <-> discord_gateway <-> llm_clients <-> manager
    <-> persona <-> phenomena <-> sai_memory <-> saiverse <-> saiverse_memory
    <-> scripts <-> sea <-> tools
```

ほかのパッケージから import されている回数の上位は、`sai_memory` 1,554、`saiverse` 1,334、`sea` 841、`database` 727、`tools` 403。モジュール単位では `database.models` (491)、`sai_memory.memory.storage` (377)、`sai_memory.arasuji.storage` (178)、`tools.context` (134)。関数の中に書かれた import は 4,811 箇所ある (テストを含む)。下の層のパッケージから上の層のパッケージへの import の、いまの数は §3.3 に書いた。

---

## 3. 指摘事項

優先度の意味は前回と同じである。P1 = 該当のサブシステムを次に触る前に、準備のリファクタを検討する。P2 = 触るときに段階的に解消する。P3 = 認識しておけばよい。手が空いたときの掃除に向く。P4 = ついで直しで消える小物。

§3.1〜§3.8 は前回の指摘事項の現在で、節番号を前回と揃えてある (ほかの文書が節番号で参照しているため)。§3.9 以降が今回の新しい指摘事項である。

### 3.1 [P1] `sea/runtime_llm.py` の内側の関数 `node` — 悪化

**前回から何が変わったか** (確認済み: 行数。報告のみ: 増えた経緯): 前回 1,616 行だった内側の関数 `node` は、分割設計書 [`docs/issues/runtime_llm_node_split_design.md`](../issues/runtime_llm_node_split_design.md) の Phase 0 と Phase 1 で一度 1,233 行まで減り、その後 2,186 行 (`sea/runtime_llm.py:5722-7907`) になった。`_run_spell_loop` は 529 行から 1,468 行になった。膨らんだのは、停止ボタン、下書きの行の後始末、Beat 単位への記録の分割を入れた時期である。

**いまの症状** (報告のみ):

- 内側の関数 `node` の中に、Beat の出口で実行される後始末の関数が二つできた (`_save_draft_on_beat_death` 5907-6048、`_backfill_memory_on_beat_death` 6050-6172)。この二つの関数の中では、`node` のローカル変数 11 個 (`pipeline_msg_id`、`pipeline_finalized`、`beat_said`、`_stream_progress` ほか、宣言は 5845-5882) が読み書きされる。
- 設計書の Phase 2 (ストリーミングの有無とツールの有無による 4 経路を、4 つの関数に分ける) の前提が半分崩れている。設計書では `BeatExecution.text` を「表示用の本文」としているが、いまの表示には `BeatSegment` の列が使われている。
- ツールあり側の 2 経路 (6302-6830) は、同梱のどの Playbook からも使われていない (確認済み: `available_tools` を持つ Playbook の JSON は 0 件)。

**直し方の案**: 設計書の §3.1 をいまのコードに合わせて書き直す。Phase 2 の最初の一手を「`node` のローカル変数 11 個を一つの dataclass に移し、二つの後始末の関数を `node` の外へ出す」に変える。4 経路に分けるのはその後にする。分割の前に、§3.11 のテスト側の準備 (`MagicMock(spec=SEARuntime)` への置き換え) を済ませる。

**手を入れる目安**: 停止、中断、下書きの行、Beat の分割まわりの次の修正の前。

この関数の中にある「同じ規則の複製」は §3.9 の表 (S1〜S5) に、実行されない分岐は §3.7 にまとめた。

### 3.2 [P1] `SessionLifecycle` — 抽出は済んだが、移した先が同じ問題を抱えた

**前回から何が変わったか** (報告のみ): 前回の直し方の案「`SEARuntime` から Anchor、Metabolism、Chronicle、context の組み立てを抽出する」は実施された ([`docs/issues/session_lifecycle_extraction_design.md`](../issues/session_lifecycle_extraction_design.md) の Step 1 と Step 2、2026-07-08 完了)。Anchor (anchor) は、LLM に送る履歴が、どの発言から始まるかを覚えている記録で、ペルソナとモデルの組ごとに持つ。`sea/runtime.py` に Anchor と Metabolism 系のメソッドは残っておらず、メソッドは 90 個から 81 個に減った。一方で、抽出した時点で約 1,090 行だった対象が、いまは 113 メソッド・7,433 行の `SessionLifecycle` になっている (確認済み: 行数とメソッド数)。設計書の Step 3 (Session を統一して制御する) は未着手である。

**いまの症状** (報告のみ): クラスの中に、少なくとも 9 種類の仕事がある。

| 仕事 | おおよその行 | 持っている状態 |
|---|---|---|
| A. 提示している量を数える処理と知覚 | 265-460、5737-5969 | 警告を一度だけ出すための集合 |
| B. anchor の行と、キャッシュの状態 | 534-1205、1836-2122 | なし (DB を読み書きするだけ) |
| C. Metabolism の起点の解決と、Sluice (Metabolism の中で、古い会話から記憶のメモを抜き出す処理) のマーカー | 1224-1835 | 警告用の集合 |
| D. LLM に提示する履歴の範囲と、fold (提示する履歴のうち、古い部分を Chronicle に置き換えて見せている範囲) | 2276-2814 | なし |
| E. Metabolism を動かす処理 | 2123-2275、5251-5736 ほか | レート制限の記録 |
| F. 手動で実行するための関数と、head の作り直し | 2896-3288 | なし |
| G. window_refill (Chronicle に置き換えていた履歴を、元の発言に戻す処理。履歴の復元)、floor (送る量が上限を超えないようにする、最後の切り詰め)、refold (復元した履歴を、もう一度 Chronicle の表示に戻す処理) | 3427-4865 (18 メソッド) | floor を実行した時刻 |
| H. cold sweep (キャッシュの期限が切れた履歴を、定期的に見回って整理する処理) | 4866-5250 (9 メソッド) | 見回っている履歴の集合と、内容から計算した照合用の値 |
| I. Chronicle の生成 | 6115-7537 | 失敗と内訳の記録 |

インスタンスの状態は仕事ごとに分かれていて、仕事をまたいで共有されているのは B (anchor の行) と D (LLM に提示する履歴の範囲) だけである。つまり、B と D を別のクラスに切り出して、ほかの仕事から使えるようにすれば、G、H、I は別のモジュールへ機械的に移せる見込みが高い。

`generate_chronicle` (1,248 行) は、その中でいちばん重い。中に 21 個の仕事が並び、Chronicle を生成する本筋 (計画、`execute_plan`、最後の統合) は 100 行に満たない。残りは、確認ダイアログ (6713-6804)、`execution_ledger` (実行記録テーブル。「これから実行する」「実行した」を記録して、同じ処理が二重に走るのを防ぐ) の claim (実行記録テーブルに「これから実行する」と書き込むこと) と照合 (6833-6944)、同じ建物 (Building) にいる相手の Memopedia のページの用意 (7022-7059。Chronicle とは別の仕事)、失敗の報告である。処理の途中で抜ける return が 15 箇所以上あり、それぞれの箇所に後始末の処理が別々に書かれている。CLAUDE.md の「Comprehensibility」節に書かれている「例外処理と救済の機構が本体を覆う」状態に当たる。

**直し方の案** (挙動を変えない順):

1. `generate_chronicle` を関数ごと別のモジュールへ移す。このクラスのほかの状態への依存は 8 メソッドだけなので、`SessionLifecycle` の側は、移した先の関数を呼ぶだけの 1 行で済む。
2. その中で、`execution_ledger` の claim と照合、確認ダイアログ、終了時の報告を、それぞれ一つの関数に括り出す。
3. B と D を別のクラスに切り出し、G と H を別のモジュールへ移す。
4. `sea/coverage_repair.py` が呼んでいる非公開のメソッド (`_anchor_entry_is_hot`、`_write_refill`) を公開の名前にする。

**手を入れる目安**: 設計書の Step 3 に着手する前。または G、H、I のどれかに機能を足す前。設計書に「Step 2.5」として追記するのが自然である。

### 3.3 [P2] パッケージの循環と、下の層から上の層への import — 悪化

**前回から何が変わったか** (確認済み: import の数。報告のみ: 個々の場所): 循環に入るパッケージは 13 から 14 になった。下の層から上の層への import は、種類も数も増えた。

| 下の層 → 上の層 | 前回 | 今回 (import 文の数 / うちモジュールの先頭) | 引いているもの |
|---|---|---|---|
| `llm_clients` → `saiverse` | 17 | 29 / 17 | `media_utils`、`model_configs`、`llm_router` ほか |
| `llm_clients` → `tools` | 7 | 7 / 5 | 5 箇所は、§3.14 の古い経路で使う既定値 (指定が無いときに使われる値) のためだけにある |
| `llm_clients` → `sea` | 0 | 8 / 8 | 全部 `sea.cancellation` |
| `sai_memory` → `saiverse` | 4 | 21 / 5 | `clock`、`usage_tracker`、`model_configs`、`memory_weave_llm` ほか |
| `sai_memory` → `scripts` | 1 | 1 / 0 | `sai_memory/arasuji/storage.py:1409` → `scripts.arasuji.build_arasuji_core` (確認済み) |
| `sai_memory` → `llm_clients` | (未計測) | 6 / 3 | LLM クライアントの生成 |
| `database` → `saiverse` | 3 | 11 / 1 | `data_paths`、`__version__`、`media_utils` ほか |
| `database` → `sai_memory` | 0 | 15 / 0 | 全部 `database/system_notice_migration.py` の中 |
| `sea` → `api` | 0 | 9 / 0 | 全部 `api.ui_messages.ui_message` |
| `saiverse` → `api` | 0 | 5 / 0 | 同上 |
| `manager` → `api` | 1 | 1 / 1 | `manager/runtime.py:13` → `api.deps.avatar_path_to_url` (前回のまま) |
| `api` → `scripts` | (未計測) | 15 / 1 | `scripts.update_engine`、`scripts.snapshot` |
| `manager` → `scripts` | 1 | 3 / 0 | `manager/history.py` → `scripts.snapshot` (呼び出し元の無いメソッドの中) |

前回の直し方の案のうち実施されたのは、`manager/admin.py` から `scripts.import_playbook` への import を無くしたこと (2026-10-03) だけである。

**原因は前回と同じである。** どのパッケージからも使う小さな関数や設定が、上の層のパッケージに置かれている。今回それが `api/` にも増えた。`api/ui_messages.py` は依存の無い 10 行の関数で、`api.deps.avatar_path_to_url` も依存の無い関数である (報告のみ)。

**直し方の案**:

1. **関数を移すだけで切れるもの** (単独でやれる小さな掃除):
   - `ui_message` と `avatar_path_to_url` を、依存の無いモジュールへ移し、`api/` 側には再 export を残す。これで、`sea`、`saiverse`、`manager` から `api` への 15 箇所の import が無くなる。
   - `scripts.arasuji.build_arasuji_core.regenerate_entry_from_messages` を `sai_memory/arasuji/` へ移す (§3.9 の M2 と同じ作業)。
2. **ほかのパッケージが、定数や小さな関数を `scripts/update_engine.py` (4,675 行) から import している件** (報告のみ): `api/routes/system.py`、`admin.py`、`backups.py`、`saiverse/environment_alerts.py`、`database/seed.py` が、定数、記録の読み書き、`.env` の読み込みを `scripts.update_engine` から import している。非公開の名前 (`_has_posix_launcher_ancestor`) まで引いている。定数と小さな関数を、標準ライブラリだけに依存する小さなモジュールへ移し、`update_engine` は再 export する。
3. **どのパッケージからも使う小さな関数や設定の、切り出しやすさ** (報告のみ): `saiverse/data_paths.py`、`references.py`、`playbook_scope.py` は、アプリ本体を import していないので、そのまま移せる。`logging_config.py` は、定数を一つ移せば、そのまま移せるようになる。`media_utils.py`、`model_configs.py`、`model_defaults.py`、`usage_tracker.py`、`media_summary.py` は、本体の処理が中に書かれているので、先にその処理を切り離す必要がある。

**手を入れる目安**: 1 はいつでもやれる。2 は `update_engine.py` を分割したくなったとき、または `api/routes/system.py` を触るとき。3 は、どのパッケージからも使う小さな関数や設定を、新しく足したくなったとき。一括の移行はしない。

### 3.4 [P1] `frontend/src/app/page.tsx` — 悪化 (前回は P2)

**前回から何が変わったか** (確認済み: 行数と hook の数。hook は、画面のコンポーネントの状態と処理をまとめた関数): 3,092 行から 4,992 行になった。`useState` 64、`useRef` 30、`useEffect` 26、`useCallback` 11、`useMemo` 7。前回の直し方の案 (`useChatSession`、`useBuildingState` のような hook への抽出) は行われていない。新しく足した機能は外へ出ている (`hooks/useRuntimeAlerts.ts`、`lib/useBuildingDetails.ts`、`lib/chatPolling.ts`、`components/ChatInput.tsx` ほか) が、チャットの送受信、表示している建物、サーバーとの再接続の状態は、全部このファイルに残った。優先度を P1 に上げた。

**いまの症状** (報告のみ): 一つのコンポーネント `Home` (347-4992) の中に、十数の仕事がある。流れてくる返事を読む関数 `consumeReplyStream` が約 970 行 (2397 から)、送信の `handleSendMessage` が約 225 行、発言の吹き出しを描く `messages.map` の本体が約 380 行で、コンポーネントに切り出されていない。`messages` と `currentBuildingId` は、ほぼ全部の仕事の処理の中で読み書きされている。

**先に直すべき障害** (確認済み): テストが、`page.tsx` のソースをコメントの文字列で切り出して実行している (`frontend/scripts/test-chat-polling-cursor.cjs:96-97`、`test-chat-history-pagination.cjs:10-11`)。hook へ抽出すると、挙動が正しくてもテストが落ちる。**抽出の最初の一手は、このテストを、切り出した先のモジュールを import する形に変えることである。**

**直し方の案** (挙動を変えない順): まず、吹き出しを `MessageBubble` コンポーネントへ切り出す。次に、`consumeReplyStream` を、イベントの型ごとの関数に分ける。その次に、起動、再接続、更新を hook へ出す。最後に、表示している建物を hook へ出す (§3.9 の F1)。

**手を入れる目安**: チャット画面に機能を足すとき。流れてくるイベントの型を足すとき。

### 3.5 [P3] `SAIVerseManager` — ほぼそのまま

**前回から何が変わったか** (報告のみ。定義の位置は確認済み): mixin (ほかのクラスに混ぜて使う、メソッドのまとまり) は 10 個のまま、メソッドは 115 個から 113 個、`__init__` は 391 行から 360 行になった。113 個のうち 63 個は、サービス (`AdminService`、`RuntimeService`、`ItemService`) のメソッドを 1〜2 文で呼ぶだけである。

**進んでいない理由**: 前回の直し方の案は「mixin ではなくサービスへ寄せる」だったが、サービスの側が mixin を継承している。`RuntimeService` は 5 つの mixin を継承し (`manager/runtime.py:168`)、`AdminService` は 3 つを継承する (`manager/admin.py:158`)。同じ mixin が 2〜3 個のクラスに入った結果、同じメソッドの定義が複数ある。

- `create_ai` が 3 箇所 (`saiverse/saiverse_manager.py:1962`、`manager/admin.py:1644`、`manager/persona.py:934`)。`delete_ai` も 3 箇所。`get_linked_tool_ids` は 4 箇所 (確認済み)。
- `manager/persona.py` の版の docstring (関数やファイルの先頭に書く説明文) には、「`AdminService` 側の同名の定義と行単位の複製で、片方を変えたらもう片方も揃えること」と書かれている (報告のみ)。この版を通る呼び出し元は無い。
- `AdminService` の中では、状態が、構築したときの値として複製されている (`admin.py:178` の `self.items = state.items`)。`ItemService` が後から辞書を付け替えるので、`admin.items` は空の辞書を指したまま残る (報告のみ)。

**直し方の案**: `manager/persona.py` の `create_ai`、`delete_ai`、`get_linked_tool_ids` と、`manager/blueprints.py` の `get_linked_tool_ids` を削除する (挙動は変わらない)。`RuntimeService` の継承から、使われていない mixin を外す。サービスの中に状態を複製して持つのをやめ、`self.state.X` を読む形にする。

**手を入れる目安**: ペルソナの作成と削除、ワールドエディタに触る前。削除は単独でやれる。

`AdminService.update_ai` (353 行、30 個の引数) と、建物の保存でメモリ上の `Building` を手で書き換えている件は §3.13 に書いた。

### 3.6 [P3] `tools/context.py` の ContextVar — 増えた

(報告のみ) ContextVar (実行中の処理ごとに値を持てる変数) は 10 本から 12 本になった。「誰が set して誰が読むか」の対応表は、まだどの文書にも無い。設計としての評価は前回と同じ (欠陥ではなく意図した設計) である。今回見つかったことは二つある。

- reset されない set が二つある (`sea/runtime_emitters.py:372, 506, 603` の `set_active_message_id`、`saiverse/composite_actions.py:592`)。
- `persona_context` に渡すペルソナのフォルダの求め方が、呼ぶ側ごとに 4 通りある。フォルダが分からないときに、代わりにカレントディレクトリ (プログラムを起動したときの作業フォルダ) を使うもの (`sea/runtime_nodes.py:69-70` ほか 3 箇所)、`persona.persona_dir` を読むもの (この属性は `PersonaCore` に無い。2026-09-26 の監査 §2 の指摘事項)、`sai_memory.persona_dir` を読むもの、`None` を渡すもの (`api/routes/people/arasuji.py:308`。文字列の "None" になる) である。

**直し方の案**: ペルソナのフォルダを求める関数を一つにして、4 通りをそれへ寄せる。分からないときは、黙って別の場所を使わずに、失敗させる。

### 3.7 [P3] 廃止された概念と使われていないコード — 中身が入れ替わった

前回の 7 件のうち、ConversationManager は 2026-11-28 (`6801397f`) にクラスごと撤去された。残りと、今回新しく見つかったものを表にまとめた。**「呼び出し元なし」は、`git grep` で定義以外の参照が 0 件だったという意味である。利用者が自分で作った Playbook やアドオンからの参照は、リポジトリの外なので確かめられない。**

**(a) 廃止された概念の残り**

| 概念 | いまの状態 | 場所 | 確認 |
|---|---|---|---|
| BuildingToolLink と、DB の `Tool` テーブル | **書き込みは動いていて、それを読む処理がどこにも無い。** 建物の設定の画面は今も `tool_ids` を保存する。実行する関数 `execute_tool` は、ほぼ同じ文面で 2 箇所にあり、外からの呼び出し元が無い。この関数は `TOOL_REGISTRY` の許可の検査を通らずにモジュールを読み込むので、誰かが呼び出し元を足すと、この検査を通らずにモジュールを実行できるようになる | `saiverse/saiverse_manager.py:1576`、`manager/runtime.py:1451`、`manager/admin.py:913-917`、`api/utils/enum_resolver.py:195-220`、`frontend` の `WorldEditor.tsx`、`BuildingSettingsModal.tsx` | 呼び出し元 0 は確認済み。ほかは報告のみ |
| multi-city (街どうしの行き来) | 凍結。`manager/visitors.py:40-116, 149-215` は、冒頭の `return` の後に凍結前の実装が残っている。`manager/background.py` (148 行) のポーリングは登録されない。`database/api_server.py` は、503 を返すためだけに毎回の起動で子プロセスとして立つ (`main.py:547-553`) | 同左 | `return` の後に残してあるコードと、`main.py` の起動は確認済み |
| v1 のメタ判断 | 撤去済み。v1 の名前の設定 `META_JUDGMENT_CONFIG` の中に、いまも使われている設定 `keep_cache_alive` が置かれている。`meta_judgment_log` への書き込みは、3 つの列が常に同じ値になる (`sea/runtime_graph.py:432-470`) | 同左 | `alert_track_id` の読み出しが 1 箇所だけなのは確認済み |
| Track | ランタイムは撤去済み。引数、docstring、テスト用の代用品に名前が残っている (`run_work_session(track_id=…)`、`sea/runtime.py:2853` の docstring、`tests/test_game_lifecycle.py:44-62` の `FakeTrackManager`、画面の `TermHint.tsx`) | 同左 | 報告のみ |
| working_memory | テーブルの作成 (`saiverse_memory/adapter.py:223-230`)、読み書きのメソッド (560-605)、ツール `update_working_memory` が残る。テストの中で、ロックの競合を確かめるための空きのテーブルとして流用されている | 同左 | 報告のみ |
| memory_notes (v1 のメモの方式) | `sai_memory/memory/note_extractor.py` (318 行) と `note_organizer.py` (477 行) は、スクリプト 2 本とテストからしか呼ばれない。API の `/memory-notes` は登録されているが、画面のコンポーネント `MemoryNotesViewer.tsx` はどこからも読み込まれていない | 同左 | 画面のコンポーネントの参照 0 は確認済み |
| vividness (Memopedia の鮮明さを時間とともに下げる処理) | landscape で廃止が確定しているが、更新する関数 `apply_vividness_decay` と、スレッドごとにページを開閉する古い仕組み一式が残る | `sai_memory/memopedia/core.py:695-856`、`memopedia/storage.py:981-1075` | 報告のみ |
| Emotion | モジュールは撤去済み。属性と列の読み込みだけが残る | `persona/core.py:107`、`persona/bootstrap.py:29-33` | 報告のみ |
| 目的の木 (persona_task。ペルソナの「やりたいこと・やること」を置いていた仕組み) | 廃止済み。`persona/tasks/` は、廃止された仕組みの古い呼び出し方を残すためだけのコードで、使うのはツール `get_task_summary` だけ | 同左 | 報告のみ |
| 古い Playbook のルーター | `sea/runtime.py` の `_append_router_function_call` ほか 3 つのメソッドと、`saiverse/llm_router.py` の `route` | §3.14 | メソッド 4 つの参照 0 は確認済み |
| スペル (Spell) の権限の検査 | 許可する対象の表 `TASK_CONTROL_SPELLS` が空なので、常に素通しになる。その検査を呼ぶ処理が 2 箇所に残る | `sea/mode_spell_permissions.py:42`、`sea/runtime_llm.py:4359-4382, 5336-5364` | 確認済み |

**(b) 呼び出し元の無いコード** (単独でやれる掃除の候補)

| 場所 | 内容 | 確認 |
|---|---|---|
| `sea/runtime_llm.py:7144-7175` | どうやっても実行されない分岐 (ストリーミングの条件が `speak` が真であることなのに、その内側で偽を判定している) | 確認済み |
| `sea/runtime.py` | `_append_router_function_call`、`_apply_output_mapping`、`_resolve_nested_value`、`_load_playbook_from_disk` | 確認済み |
| `sea/session_lifecycle.py:6146, 1188` | `is_memory_weave_context_enabled` (同じ設定を読む別の関数と、既定値が逆)、`clear_anchor_entries` | 報告のみ |
| `saiverse_memory/adapter.py` | `update_overview` (存在しないモジュールを import する)、`recent_messages`、`update_message_content`、Stelis (本線の会話から文脈を切り離して作業するためのスレッドの仕組み) の 3 メソッド | 報告のみ |
| `saiverse/saiverse_manager.py:2158-2181` と `manager/admin.py:2209-2284` | `update_playbook`、`delete_playbook`、`get_playbook_details` | 確認済み |
| `manager/history.py:72-245` | バックアップ系の 6 メソッド。先頭で例外を投げた後に、到達しないコードが続く | 報告のみ |
| `saiverse/saiverse_manager.py:1506-1562` | `stop_autonomy` (docstring には「停止ボタンの経路」と書かれている) | 報告のみ |
| `persona/core.py:199-219` | `fetch_pending_events`、`archive_events`、`get_execution_state` | 報告のみ |
| `main.py:189, 482` | `cleanup_and_start_server`、`global` に並ぶ 4 つの名前 | 確認済み |
| `llm_clients/gemini.py:2078-2103` | `_call_with_client` | 確認済み |
| `builtin_data/playbooks/public/` | `sub_think_meta`、`track_social`、`track_external` (どこからも起動されない) | 確認済み |
| `builtin_data/tools/` | 73 個のツールのうち 19 個が、リポジトリの中のどこからも参照されない (§3.14) | 報告のみ |
| `scripts/` | 11 本が、コード、テスト、`.bat`、`scripts.md` のどこからも参照されない (§3.12) | 報告のみ |
| `frontend/src/components/` | `common/TermHint.tsx`、`memory/MemoryNotesViewer.tsx`、`memory/PulseLogsViewer.tsx`、`tutorial/steps/StepDefaultModel.tsx`、`StepLightweightModel.tsx` | 確認済み |
| `start_dev.sh`、`start_dev.ps1` | 古い世代の起動スクリプト。参照は `landscape.md` の 1 件だけ | 確認済み |

掃除するときは、env 変数や設定で古い経路を残さずに、消すなら消す。

### 3.8 [P4] 小物

- **BOM 付きのソースが 9 ファイル** (前回 8): `main.py`、`discord_gateway/permissions.py`、`discord_gateway/saiverse_adapter.py`、`builtin_data/tools/__init__.py`、`builtin_data/tools/calculator.py`、`builtin_data/tools/get_memory_weave_context.py` (今回増えた)、`scripts/chatlog_fix.py`、`tools/adapters/__init__.py`、`tools/adapters/openai.py`。
- **ruff の設定が二つある** (確認済み): `pyproject.toml:37-43` の `[tool.ruff]` は、同じ場所に `ruff.toml` があるので使われていない。`ruff.toml` は未使用の import (F401) を検査から外している (報告のみ)。そのため `main.py` や `saiverse/saiverse_manager.py:55-56` の未使用の import は検査に出ない。
- `scripts/gen_reference_docs.py:68` の `# noqa:` の後に説明文があり、ruff が警告を出す。
- `sea/runtime_llm.py` と `sea/runtime_utils.py` に、`LOGGER.info("[DEBUG] …")` が 19 行ある。`novel_writing` という Playbook 専用のデバッグログが、全部の LLM ノードの処理の先頭にある (5813-5820)。(報告のみ)

### 3.9 [P1] 同じ規則が、複数の場所に手で複製されている

今回の中心の指摘事項である。次の表は、同じ規則や同じ手順が二箇所以上に書かれているものを並べた。「食い違い」の列は、複製同士が既に違う挙動になっているかどうかである。**「食い違い: ある」の行は、いま片方だけが古い規則で動いている。**

CLAUDE.md の「After a failure we caused」節の言い方で言えば、これは一つ一つの不具合ではなく、同じ型の欠陥の集まりである。型は「一つ一つの関数は共通にしたが、その関数をどの順で呼ぶか、前後にどんな処理を足すかを、呼ぶ側がそれぞれ書いた」である。レビューの指摘を片方ずつ反映した跡が、コメントに残っている箇所が多い。

**記憶 (Chronicle、Sluice、想起。想起は、ペルソナが過去の記憶を探して呼び出すこと)**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| M1 | Chronicle を作る計画の組み立て (処理済みの発言の SQL → `plan_alignment` → `split_plan_for_absorption` → `plan_absorption` → `merge_standalone_chunks`) | `sea/session_lifecycle.py:6453-6616`、`sai_memory/arasuji/estimate.py:148-242`、`scripts/arasuji/build_arasuji_core.py:734-782`、`sea/coverage_repair.py:790-803`。SQL は `api/routes/people/arasuji.py:459, 469` にもある | **ある。** コマンドラインの版 (`build_arasuji_core.py:911-917`) だけ、チャンクごとの上位要約への統合 (`after_chunk`) が無い。[`docs/intent/arasuji_levels.md`](../intent/arasuji_levels.md) が、前に直したものがまた壊れた状態 (再発) として書いたものが、この経路に残っている | SQL の 5 箇所と `after_chunk` は確認済み |
| M2 | 記憶整理用のモデルの決め方 | 正: `saiverse/memory_weave_llm.py` (docstring に「決め方はここの 1 本に固定する」と書かれている)。複製: `scripts/arasuji/build_arasuji_core.py:402-403` | **ある。** Chronicle を再生成する処理 (`api/routes/people/arasuji.py:1067`) では複製のほうが呼ばれるので、ペルソナごとの設定は読まれず、環境変数でモデルが決まる。同じ画面で見積もりを出す処理 (`arasuji.py:181`) では、ペルソナの設定が優先される。しかも `build_arasuji_core` が、動いているサーバーから import されただけで、`sys.path` の変更、`.env` の読み込み、環境変数 `SAIVERSE_SKIP_TOOL_IMPORTS` の設定、ログの設定が実行される (42-49、75) | 確認済み |
| M3 | Chronicle の「生成してから差し替える」手順 (Fragment (Memopedia のページを作っている、知識の一片) の付け替えと巻き戻し、知覚のバッチの付け替え) | `sai_memory/arasuji/storage.py:1471-1620` (`regenerate_entry`)、`sai_memory/arasuji/absorption.py:1075-1237` (`run_absorption`) | ある (失敗したときの巻き戻しの扱いが違う) | 報告のみ |
| M4 | Sluice の処理で、「処理済みの印の次から」を数える規則 | `sea/sluice.py:2450` `_compute_span`、`sea/sluice.py:5286` `_count_new_since_marker`、`sea/session_lifecycle.py:1660` `_sluice_unseen_window_messages` | 細部が違う (比べ方、末尾のときの結果) | 報告のみ |
| M5 | Sluice の 3 つの LLM の実行経路の、`execution_ledger` の使い方 | `sea/sluice.py:3386-3470、4280-4330、4790-4835` | 小さい | 報告のみ |
| M6 | 想起 `unified_recall` の呼び出し元の、本文の差し替えとロックの取り方 | `builtin_data/tools/memory_recall_unified.py:47-81`、`api/routes/people/recall.py:510-568`、`api/routes/people/core_memory.py:190`、`sea/auto_recall.py:1746` | **ある。** `recall.py` の処理だけでロックが取られず、しかも同じ場所で書き込み (テーブルの初期化) が実行される | 報告のみ |
| M7 | DB の列を足す書き方 | 5 通りの書き方が `sai_memory/` の 6 ファイルにある | **ある。** `sai_memory/perception_buffer.py:204-244` では、列を足す文が失敗しても、その失敗が全部黙って捨てられる | 報告のみ |
| M8 | LLM の使用量の記録 | 共通の関数 `saiverse/usage_tracker.py:346` `record_client_usage`。複製: `sea/runtime_llm.py:438` と同 4867-4924、`sea/work_session.py:809`、`sai_memory/arasuji/generator.py:41`、`sai_memory/memopedia/generator.py:332` | **ある。** 失敗した呼び出しを記録するかどうかと、anchor の更新が失敗したときに、それを受け止めて何もせずに先へ進むかどうかが違う。`sai_memory/curation_ops.py:776` では、どのペルソナの使用量かが渡されていない | 定義が 4 つあることは確認済み |

**SEA (Playbook の実行)**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| S1 | スペルの結果を記録に書く書式 (`[Spell Result: 名前]`) | 書く側: `sea/runtime_llm.py:3829、4458、5378`。読む側: `sai_memory/arasuji/generator.py:181` の正規表現、`sai_memory/memory/storage.py:603`、`sea/eviction_plan.py:25` | まだ無い。ただし書式の定数が無いので、書く側の書式を変えると、Chronicle の生成の処理で、エラーが出ないまま名前を取り出せなくなる | 確認済み |
| S2 | 締めの Beat の確定 | `sea/runtime_llm.py:3890-4054` (`_close_streaming_beat`) と、内側の関数 `node` の中の 7239-7296、7376-7461 | ある (3 点。理由はコメントに無い) | 報告のみ |
| S3 | 「何も言っていなければ取り下げ、言っていれば途中まで保存」 | `sea/runtime_llm.py:6011-6040、6998-7027、7314-7370` | 小さい | 報告のみ |
| S4 | 画面へ送るイベントの組み立て | `"type": "say"` が 6 箇所、`streaming_complete` が 4 箇所、`streaming_discard` が 5 箇所 | **ある。** 7789 の `say` だけ `message_id` が無い。`reasoning` を載せる処理は、2026-09-19 に 3 回直されている | 件数は確認済み |
| S5 | anchor からの履歴の読み取り (本番と、プレビュー) | `sea/runtime_context.py:1064-1097、1148-1164` | 小さい | 報告のみ |
| S6 | `execution_ledger` の手順 (claim → 実行中の印 → 放棄) | 前後の処理をまとめた関数が 3 種類 (`saiverse/judgment_points.py:1513-1558`、`saiverse/autonomy_wiring.py:366-384`、`saiverse/execution_ledger_wiring.py:396-426`) と、直接の呼び出しが 9 箇所 | ある。「`execution_ledger` が無くても動く」ための分岐が 9 箇所に残る。2026-09-26 の監査には「全部片付けた」と書かれている | 報告のみ |

**API と manager**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| A1 | 背景で動くジョブ (Chronicle の生成、記憶の抽出、取り込みなど) の状態を持つ辞書 | `api/routes/people/` の `arasuji.py:24`、`sluice.py:34`、`memopedia.py:34`、`import_chatlog.py:24, 27, 52`、`import_claude.py:41`、`import_muse.py:75`、`native_export_import.py:27`、`reembed.py:13`、`api/routes/addon_catalog.py:104, 106` | **ある。** 「まだ終わっていない」とみなす状態の集合が、`arasuji.py:66` は 4 つ、`sluice.py:73` は 3 つ。Memopedia のジョブでは、どのペルソナのジョブかが記録されない。[`docs/issues/generation_job_stores_shared_quirks.md`](../issues/generation_job_stores_shared_quirks.md) には 2 箇所だけが記録されている | 辞書の数と状態の集合は確認済み |
| A2 | Playbook の行を DB に書く | `api/routes/world.py:805-941`、`builtin_data/tools/save_playbook.py:113-148`、`saiverse/playbook_sync.py:232-281`、`scripts/import_all_playbooks.py:130-215` | **ある。** `world.py` の処理では、表示名や出どころのハッシュの列が書かれない。`import_all_playbooks.py` では、Playbook のフォルダを読む順番が `playbook_sync.py` と違う。[`docs/issues/playbook_sync_overwrite_contract.md`](../issues/playbook_sync_overwrite_contract.md) の症状の出どころ | 報告のみ |
| A3 | Origin (リクエストを送ってきたページの出どころのアドレス) の検査 | `api/owner_auth.py:43-52`、同 199-218、`api/routes/voice_call.py:85-89` | ある (許す Origin の集合が 3 通り) | 報告のみ |
| A4 | 「ペルソナが存在するか」の判定 | `api/routes/people/` に 5 通り | ある (画面によって、同じペルソナが見えたり 404 になったりしうる) | 報告のみ |
| A5 | 建物の削除 | 正: `manager/admin.py:649-832`。複製: `api/routes/people/persona_pack.py:1051-1125` | ある (複製の側では、リアルタイムスペル (ペルソナや建物に紐付けておき、ターンのたびに自動で実行して、結果をコンテキストに差し込むスペル) の紐付けやアイテムの片付けが行われない) | 報告のみ |
| A6 | リアルタイムスペルの紐付けの追加、一覧、削除 | `api/routes/people/realtime_spell.py:41-130`、`api/routes/world.py:946-1035` | 無い (丸ごとの複製) | 報告のみ |
| A7 | 召喚できるペルソナの一覧 | `manager/runtime.py:377-389` (特殊なペルソナを除く。呼び出し元なし)、`api/routes/people/summon.py:9-38` (除かない) | **ある。** 規則を足した側が使われていない | 報告のみ |
| A8 | ユーザーの発言の受け付け | `manager/runtime.py:601-693` (Discord 用)、同 695-1019 (画面用) | **ある。** Discord 用の版には、現在地の照合と、送信が重複するのを防ぐ処理と、ペルソナごとにエラーを受け止める処理が無い | 報告のみ |
| A9 | NDJSON (1 行に 1 件の JSON を並べる形式。チャットのストリーミングで使う) の先頭行と末尾行の組み立て | `api/routes/chat.py:1255-1327、1344-1358、1410-1424` | 無い | 報告のみ |

**LLM クライアント**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| L1 | 構造化出力のスキーマを、厳密なモード用に整える | `llm_clients/openai.py:404-439` (OpenAI と NIM (NVIDIA が提供する LLM の接続先) のクライアントで使われる)、`llm_clients/schema_utils.py:32-74` (Codex のクライアントだけで使われる。docstring には「こちらが正」と書かれている) | **ある。** 古いほうは `required` の並びが実行のたびに変わりうる (`list(set(…))`) | 確認済み |
| L2 | 構造化出力を渡したときに返す値 | 各クライアント | **ある。** 辞書を返すもの、失敗すると生の文字列を返すもの、JSON の文字列を返すものが混ざる。同じ Playbook でも、モデルを替えると失敗の出方が変わる | 報告のみ |
| L3 | エラーの分類 | `llm_clients/openai_errors.py:19-97` と `anthropic_retry_policy.py:18-86` がほぼ同じ複製。xAI、Gemini、Ollama は独自 | ある (2026-09-26 の監査 §3B) | 報告のみ |
| L4 | Gemini の送信の設定の組み立て | `llm_clients/gemini.py:2191-2237、3231-3270` | ある (構造化出力の付け方が違う) | 報告のみ |
| L5 | Ollama の要求の組み立てと再試行 | `llm_clients/ollama.py` の中に 9 回 | **ある。** ストリーミングの版では、引数 `tools` が一度も使われない (ツールの定義が LLM に送られない)。使用量が記録されるのは 9 経路のうち 2 つだけ | 報告のみ |
| L6 | 音声と動画を、説明の文に置き換える | `llm_clients/gemini.py:1877-1957` と `llm_clients/utils.py:506-582` | ある (要約が無いときの文が違う) | 報告のみ |

**画面 (frontend)**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| F1 | 表示している建物を切り替える手順 | `page.tsx:1166-1177、1385-1395、1405-1417、1447-1462、1697-1709、1896-1913、1951-1959` | **ある。** 再接続のときの 1951-1959 だけ、履歴の読み込み済みの印を戻す行 (`setIsHistoryLoaded(false)`) が無い | 確認済み |
| F2 | 流れてくる発言の添付の URL を作る | `page.tsx:2770-2793、2876-2899`。サーバー側は `api/routes/chat.py:148-209` | **ある。** 画面側の処理では、音声と動画が画像として扱われる | 報告のみ |
| F3 | 流れてくるイベントを、どの吹き出しに足すかの判定 | `page.tsx:2592-2835` の中に、イベントの型ごと | ある (話者を照合するのは一つの型だけ) | 報告のみ |
| F4 | 建物の詳細の取得 | `page.tsx` の中に 3 系統、ほかに 4 箇所 | ある (`fetchBuildingInfo` の処理だけで、応答が届いたときに、いま表示している建物と同じかが確かめられない) | 報告のみ |
| F5 | 設定の数値の欄を確定したら保存する | `GlobalSettingsModal.tsx:435、492、602、621` | ある (Gemini の 2 つの欄には、打ち直した値を守る仕組みが無い) | 報告のみ |

**起動、更新、移行**

| 番号 | 何の規則か | 複製のある場所 | 食い違い | 確認 |
|---|---|---|---|---|
| U1 | マイグレーションの後に走らせる処理の一覧 | `database/migrate.py:544-585` (全部を書き換えるとき)、`main.py:345-435` (起動のとき) | **ある。** コマンドラインで `python database/migrate.py` を実行すると、差分があれば必ず、全部を書き換える処理が呼ばれる。起動のときの処理は呼ばれない。CLAUDE.md では、スキーマの変更をコピーで試すときにこのコマンドが勧められているが、それで確かめられるのは、本番の起動のときとは別の処理である | コマンドラインから呼ばれる処理は確認済み |
| U2 | 起動の前の確かめ (終了コードによる分岐) | `start.bat`、`start-dev.bat`、`start.sh`、`start-dev.sh` | いまは合っている。2026-10-24 に、dev 版への入れ忘れを直している | 一部確認済み |
| U3 | 「SAIVerse が動いているか」の判定 | `saiverse/runtime_marker.py:125-185`、`scripts/update_engine.py:1250-1321`、`scripts/setup_venv.py:648-694` | 許す誤差が違う (0.01 秒と 1.0 秒)。複製そのものは意図したもの | 報告のみ |
| U4 | `addon.json` の読み込み | 11 箇所 | ある (失敗したときに返すものが違う) | 報告のみ |
| U5 | 停止ボタンのための通信の差し替え | `saiverse/http_cancel.py:213-367` と 400-592 (新旧の HTTP ライブラリ用) | 無い (丸ごとの複製) | 報告のみ |

**直し方の考え方**: どの行も、直し方の案は同じ形である。「順番に呼ぶ手順」や「値の決め方」を一つの関数にして、複製の側はそれを呼ぶだけにする。挙動を変えない置き換えから始める。食い違っている箇所をどちらの挙動に揃えるかは、挙動が変わる話なので、置き換えとは別に決める。

**手を入れる目安**: その規則に次に触るとき。「食い違い: ある」のうち、利用者に見える挙動に関わるもの (M1、M2、A7、A8、F1、F2、L2、L5) は、触る予定が無くても、片方が古い規則で動いていることを知っておく価値がある。

### 3.10 [P2] v0.4 まで実行されない部分と、その止め方

**止め方は健全である** (確認済み): v0.3 で自律行動を止めている仕組みは、定数 `AUTONOMOUS_DRIVING_SHIPPED = False` (`saiverse/autonomy_wiring.py:91`) 一つで、関数 `is_autonomy_on` を呼んでいる 7 箇所の処理だけが止まる。v0.4 で定数ごと消す手順も、コードに書いてある。

**止まっている部分が大きい** (報告のみ): `saiverse/day_plan.py` の大半、`judgment_points.py`、`autonomy_wiring.py` の判断と回復の部分、`autonomy_manager.py`、`builtin_data/tools/judgment_finalize.py`、`persona_task_manager.py`、`slot_close.py`、`timetable_template.py` で、概算 1.3〜1.5 万行である。この部分のコードは、実際には一度も実行されないまま、周りが変わるたびに合わせて直す必要だけがある。

**この部分の中に、v0.3 で動いている関数が 3 つある** (1 つは確認済み): `day_plan.py` の `is_keepalive_allowed` (`sea/runtime.py:2278` で使われている。確認済み)、`get_user_conversation_state` (スペル `tell` の処理で使われている)、定数 `FACILITY_OWN_ROOM`。v0.4 で `day_plan.py` を作り直すときに、巻き添えで壊しうる。

**直し方の案**: `get_user_conversation_state` を `saiverse/user_conversation.py` へ移す (単独でやれる)。`day_plan.py` の、ライフ (ペルソナの活動時間帯。起床から就寝までの区間) を扱う部分 (1218-2499、約 1,280 行。`is_keepalive_allowed` を含む) を別のモジュールへ切り出す。廃止された仕組みのための空の実装 (`_open_slot_episode`、`_resolve_ref`) は、v0.4 の作り直しのときに引数ごと消す。

**確かめたいことが一つある** (§8 の判断 3): キャッシュの期限を延ばすための LLM の呼び出し (`sea/runtime.py:2232` の `run_cache_keepalive`) は、`is_autonomy_on` を通らず、ペルソナごとの設定値 `autonomy_enabled` が直接読まれる (確認済み)。予約されるのは、Anthropic のモデルを使い、設定 `keep_cache_alive` が有効 (既定) のペルソナである (確認済み)。自律行動を止めている定数 `AUTONOMOUS_DRIVING_SHIPPED` の説明 (`autonomy_wiring.py:76-90`) の「止めるもの」にも「止めないもの」にも、この呼び出しは載っていない。v0.3 では自律の切り替えの画面を隠しているので、利用者はこの設定値を変えられない。設計の文書 `docs/intent/life.md` の §10 の不変条件 2 には「keep-alive・TTL extend はユーザーが設定したライフの中でのみ作動する」とあるが、`is_keepalive_allowed` (`saiverse/day_plan.py`) は、その日のライフが宣言されていないときに True を返す (確認済み。関数の説明には「旧挙動のまま — 完全後方互換」とある)。v0.3 でこの呼び出しが動くのが意図どおりかどうかを、記録からは確かめられなかった。

### 3.11 [P2] テストの共通の仕組み

**(a) [P1] `test_fixtures/test_api.py` が pytest に集められる** (確認済み): `pyproject.toml` の `addopts` は `--ignore=temp --ignore=test_data` だけで、`test_fixtures` が外されていない。このファイルの `test_chat` では、テスト用の環境 (`127.0.0.1:18000`) へ、建物の移動とチャットの送信が送られる。2026-10-29 に、テスト全体を回している間にテスト用の環境のバックエンドを起動して、テスト用の環境のペルソナへ実際に発言が送られた。そのときは LLM の鍵が無かったので課金は起きなかった。各テスト関数は、失敗しても `False` を返すだけで、合格として数えられる。**直し方**: `addopts` に `--ignore=test_fixtures` を足す (1 行)。

**(b) 本番のデータのフォルダから切り離す共通の仕組みが無い** (報告のみ): `tests/conftest.py` に、データのフォルダ (`SAIVERSE_HOME`) を一時フォルダへ向ける共通の仕組みが無い。本体の側が、import された時点で行き先を決めてしまう作りになっているためである。

- `saiverse/data_paths.py:42-43` では、`USER_DATA_DIR` が import の時点で固定される。
- `database/session.py:10-34` では、import の時点で本番の DB を指す接続が作られる。
- `tools/__init__.py:531` では、import の時点で、利用者のフォルダにあるツールが読み込まれて実行される。

そのため、テストごとに一つずつ補う処理が書かれている (`SAIVERSE_HOME` の設定が 91 箇所、`USER_DATA_DIR` の差し替えが 34 ファイル 60 箇所)。一つ漏らすと、本番のデータのフォルダに触る。2026-09-11 に、同じ型の事故 (本番のログへの追記) が起きている ([`docs/issues/import_time_log_handlers_escape_isolation.md`](../issues/import_time_log_handlers_escape_isolation.md))。

**直し方の案**: 段階 1 として、リポジトリ直下の `conftest.py` で、アプリを import する前に、データのフォルダを一時フォルダへ向ける (単独でやれる)。段階 2 として、`USER_DATA_DIR` を関数に置き換える。段階 3 として、DB の接続を、使うときに作る形にする。

**(c) 補助のコードが大量に複製されている** (報告のみ): 埋め込み (文章を、意味の近さを比べるための数値の列に変えたもの) を作るクラスの、テスト用の代用品 (`DummyEmbedder` の類) が 39 個、メモリ上の DB を作る `session_factory` が 38 個、`Fake` や `Dummy` で始まるクラスが 116 ファイルに 223 個ある。`manager = SimpleNamespace(…)` が 296 箇所ある。必要な属性だけを持つテスト用の代用品を、本体の `getattr(manager, 名前, 既定値)` (1,922 箇所) と組み合わせると、本体で新しく読まれるようになった属性には既定値が使われ、テストはエラーを出さずに合格してしまう。

**(d) テストが、本体の非公開の名前に結合している** (報告のみ): `sea/runtime_llm.py` の非公開の関数を差し替えているテストが 18 本ある。`runtime = MagicMock()` (型の指定なし) が 27 箇所ある。**§3.1 と §3.2 の分割で関数を別のモジュールへ移すと、差し替えが効かなくなっても、テストは落ちず、検証だけが消える。** 分割の前に、`MagicMock(spec=SEARuntime)` へ置き換える。

**(e) 消えたテストを「歯止め」として指す記述** (報告のみ): `tests/test_event_scheduler.py:228-229` の docstring に、2026-08-22 に消えたテストが、再発を防ぐ歯止めとして挙げられている。

### 3.12 [P2] 移行と修復のコード、起動と更新のスクリプト

**(a) 「一回きりの移行」に見えるモジュールの中に、現役の機能が使う関数がある** (import の列は確認済み): `saiverse/building_retirement.py:102-125` は、`saiverse/building_id_repair.py` (v0.3.0 より前の建物の ID を直す処理) から、非公開の名前を含む約 25 個を import している。`building_retirement` は現役で、建物の削除と、毎回の起動で使われる。`saiverse/system_notice_review.py` と `saiverse_memory/adapter.py:1996` は、`database/system_notice_migration.py` から関数を import している (報告のみ)。**どちらの移行も、役目を終えたと判断してファイルを消すと、現役の機能が止まる。** 移行を消すか縮めると決めたら、その前に、両方から使われる関数を別のモジュールへ移す。

**(b) 一回きりのデータの移行を書く場所が二つある** (報告のみ。何もしない手順の数は確認済み): 一つは、版を一つずつ順に上げる手順の並び (`saiverse/upgrade_handlers.py` の `HANDLERS`、88 件) である。中身の処理があるのは v0.3.1 までの 10 件で、v0.3.2 から v0.3.36 までの 35 版には、何もしない手順が 2 件ずつある。手順が一つ抜けると起動が止まるので、リリースのたびに何もしない手順を手で足している。もう一つは、版に関係なく毎回の起動で `main.py:345-435` から呼ばれる処理である。どちらに書くべきかの決まりが、コードに無い。

**(c) 役目を終えたかどうかの判断の材料** (報告のみ):

| 対象 | いつ入ったか | 毎回の起動で走るか | 補足 |
|---|---|---|---|
| `database/system_notice_migration.py` (4,432 行) | 2026-10-28 (v0.3.27 から) | 走る | 規則が更新され続けていて、まだ現役 |
| `saiverse/building_id_repair.py` (2,347 行) | 2026-09-11 | 走る | 対象は v0.3.0 より前の建物の ID |
| `saiverse/legacy_log_import.py` (1,150 行) | 2026-08-16 | 走る | 古い `log.json` があれば、毎回全文を読んで DB と突き合わせる。「確かめ済み」の印が無いので、終わりが無い |
| `main.py` が毎回呼ぶ処理 | 2026-07〜08 | 走る | v0.3.0 より後に入ったのは 1 本だけ |

v0.2.29 (2026-06-15) から一気に上げる利用者は、いまも版を上げる手順の並びで上がる前提で、テストでもそれが確かめられている。**どれを消すかは、古い版から上げる利用者がどれだけいるかで決まるので、まはーの判断である。**

**(d) `scripts/` の中の、参照の無いスクリプト** (報告のみ): `build_memopedia_from_logs.py`、`chatlog_fix.py`、`fix_thread_timestamps.py`、`organize_to_trunk.py`、`recover_spell_messages.py`、`reproduce_import_bug.py`、`run_upgrade_handler.py`、`show_memopedia_context.py`、`split_long_page.py`、`test_addon_catalog_api.py`、`update_from_github.ps1` の 11 本。ほかに、`docs/reference/scripts.md` に「一回きり」と載っているだけの移行のスクリプトが 6 本ある。`scripts/memopedia/build_memopedia_core.py` (772 行) は、置き換えられた古い方式の抽出である。

**(e) 起動のスクリプト** (一部確認済み): `start-dev.bat` と `start-dev.sh` は、`start.bat` と `start.sh` の複製で、違いは画面の起動の仕方だけである。`update.bat`、`update.sh`、`scripts/self_update.py` は、いまは `scripts/update_engine.py` を呼ぶだけになっている。**CLAUDE.md の「Setup/Update Script Parity」節に挙げられている組には、もう同期するものが無い。実際に食い違いうるのは、`start` の 4 本である** (§3.9 の U2)。

**(f) `main.main()` が 492 行ある** (報告のみ): 引数の検査、DB の移行、manager の構築、Playbook の同期、子プロセスの起動、終了の処理、Web サーバーの組み立てが、一つの関数に並ぶ。処理の順番の依存が、コメントでしか守られていない。

**(g) 子プロセスの起動** (報告のみ): `main.py:215`、`saiverse/addon_installer.py:205`、`scripts/update_engine.py:1204, 1823` は、Windows で子プロセスを起動するときに、入出力かプロセスのグループを指定していない。[`docs/issues/main_py_child_process_signal_leak.md`](../issues/main_py_child_process_signal_leak.md) が記録しているが、行番号と記述が古い。

### 3.13 [P2] `api/routes/` と manager

- **`api/routes/config.py` (2,031 行) に、7 種類の設定がある** (報告のみ): モデルの一覧、Playbook、再起動で消える切り替え、`.env` に保存する設定、DB に保存する設定、モデルの定義ファイルの作成と削除、起動のときの警告。再起動で消えるものと残るものの区別が、ファイルのどこにも書かれていない。同じ組み立てが 2 回書かれている箇所がある (376-404 と 510-538)。**直し方の案**: 補助の関数を 3 つ括り出してから、種類ごとのファイルに分ける。URL は変えない。
- **ルートのモジュールの関数が、ほかの層から使われている** (一部確認済み): `api/routes/admin.py:135-266` の `write_env_updates` では、`.env` の書き込みに加えて、全部のペルソナの LLM クライアントの作り直しまで行われている。`api/routes/system.py:727-936` の `_launch_detached_updater` (更新のための再起動を始める関数、約 210 行) では、前準備の 4 つの失敗が全部、黙って捨てられる (808-828。確認済み)。
- **例外を受け止めて、ログを出さずに返している箇所** (報告のみ): `api/routes/people/arasuji.py` の 9 箇所と `memopedia.py` の 14 箇所では、ログを出さずに、エラーの文字列だけが 500 で返される。バックエンドのログに手がかりが残らない (2026-09-26 の監査 §3E)。
- **`AdminService.update_ai` (353 行)** (報告のみ): 30 個の引数が、`saiverse/saiverse_manager.py:1979-2043` に同じ順で複製されている。ほかの引数は「送られなければ触らない」のに、`autonomy_enabled` だけ既定値が真 (有効) なので、呼び出し元がこの引数を渡し忘れると、何の知らせも無く自律行動が有効に戻る。
- **建物の保存** (報告のみ): 建物の作成と削除の処理では、保存した後に DB から読み直される。更新の処理 (`saiverse/saiverse_manager.py:2053-2116`) だけで、メモリ上の建物の値が、コードで一つずつ書き換えられている。追加のプロンプトのファイルの欄は、送られなかったとき、DB では保たれ、メモリでは空になる。
- **モデルの定義の保存** (報告のみ): 保存する 4 つの API のうち、作成と更新の処理だけで、接続先の検査が行われる。定義を複製する操作と、チャットからの保存では、この検査が行われない。

### 3.14 [P2] LLM クライアントとツール

- **ストリーミングの古い経路** (確認済み): `generate_stream` に `tools` を渡さないと、登録されている全部のツールを送り、`saiverse/llm_router.py` の `route` で、別のモデルにツールを選ばせる。本番の呼び出し元 (`sea/runtime_llm.py:4769、6337、6893`) は必ず `tools` を渡すので、この経路には届かない。**同じ引数 `tools=None` の意味が、`generate` では「ツール無し」、`generate_stream` では「全部のツール」と逆になっている。** 新しく呼ぶ側が `tools` を省くだけで、記録されない課金が起きる。CLAUDE.md の「`llm_router.py` uses Gemini 2.0 Flash to decide tool calls」は、この使われていない経路の説明である。**直し方の案**: `tools=None` を「ツール無し」に揃え、`route` を消す。これで、`llm_clients` から `tools` への 7 箇所の import のうち 5 箇所が無くなる。
- **クライアントの間の複製**: §3.9 の L1〜L6。
- **`tools/mcp_client.py` (3,071 行)** (報告のみ): 7 種類の仕事がある。設定の 1 件を読む処理が 3 回書かれている。建物の検査 `check_building_gate` は、MCP ではないツールの検査としても使われていて、置き場所が合っていない。
- **`builtin_data/tools/`** (報告のみ): ツールは 73 個。スペルとして公開されているものが 35、Playbook から参照されるものが 9、Python から直接呼ばれるものが 6、リポジトリの中のどこからも参照されないものが 19 (`calculate_expression`、`chronicle_read_detail`、`chronicle_search`、`get_task_summary`、`invoke_phenomenon`、`memopedia_` で始まる 8 個、`memory_read_around`、`memory_recall`、`memory_search_brief`、`pdf_read`、`switch_active_thread`、`update_working_memory`)。本体が `builtin_data.tools` を直接 import している箇所が 15 行あり、同じモジュールが二つの名前で二度読み込まれる。
- **`llm_clients/factory.py`** (報告のみ): OpenAI 互換と NIM の分岐で、同じ設定の欄が 2 回読まれている。

### 3.15 [P3] そのほかの大きい関数とファイル

- **`sai_memory/unified_recall.py` の `unified_recall` (663 行)** (報告のみ): 8 段の処理がある。キーワードの検索は、5 種類の対象を同じ手順で 5 回書いている。
- **`sai_memory/memory/storage.py` (3,233 行、377 箇所から import)** (報告のみ): 8 種類の仕事がある。プロンプトに表示する本文の組み立て (1532-1780) と、Chronicle の対象の判定 (2672-3233) が、保存の層にある。
- **`saiverse_memory/adapter.py` の `SAIMemoryAdapter`** (報告のみ): 89 メソッドのうち 34 個が、別の関数を呼ぶだけのメソッドで、「失敗したら警告を出して、空の値を返す」ことだけをしている。DB の一時的な障害が、「履歴が 0 件」に見える (2026-09-26 の監査 §2)。
- **`saiverse/uri_resolver.py:308-555`** (報告のみ): 記憶のどの行を見せるかの条件を、SQL で手書きしていて、経路ごとに条件が違う。
- **画面のモーダル** (報告のみ): 共通のコンポーネント `ModalOverlay` (35 ファイルで使われている) にあるのは、背景を押したときの判定だけである。Esc で閉じる処理と、背景のスクロールを止める処理は無い。3 つのモーダルは `ModalOverlay` を使っていない。
- **画面の色** (定義の無い変数は確認済み): 定義の無い CSS 変数が 8 種ある (`--text`、`--border`、`--bg-card`、`--card-bg`、`--danger`、`--success-color`、`--font-mono`、`--error-color`)。[`docs/issues/undefined_css_variables_freeze_theme_colors.md`](../issues/undefined_css_variables_freeze_theme_colors.md) の表は 6 種で、古い。
- **画面の型** (報告のみ): 共通の API クライアントは無い。バックエンドの応答の型を、各コンポーネントが自分で書いている (`ModelInfo` が 5 個、`AddonInfo` が 3 通り)。

### 3.16 [P3] 文書と実際のずれ

CLAUDE.md には「掃除の候補は landscape §9 を見よ」という案内が書かれている。それに従うと、もう無いクラスを探し、まだ動いているものを消しかねない。

| 文書 | 書いてあること | 実際 | 確認 |
|---|---|---|---|
| CLAUDE.md の SEARuntime の節 | 古い `model_type` は `builtin_data/playbooks/archive/` に残る | `archive/` は 2026-11-28 に削除された。Playbook は `public/` の 19 本だけ | 確認済み |
| CLAUDE.md の LLM integration の節 | `llm_router.py` が Gemini 2.0 Flash でツールの呼び出しを決める | その経路には届かない (§3.14) | 確認済み |
| CLAUDE.md の Memory Stack の節 | Task storage はペルソナごとの `tasks.db` | 値の型しか残っていない | 報告のみ |
| CLAUDE.md の Setup/Update Script Parity の節 | `update.bat`、`update.sh`、`scripts/self_update.py` を同期する | 3 本とも `scripts/update_engine.py` を呼ぶだけで、同期するものが無い。食い違いうるのは `start` の 4 本 (§3.12) | 一部確認済み |
| CLAUDE.md と landscape §9 | BuildingToolLink は未使用 | 書き込みは動いている (§3.7) | 一部確認済み |
| landscape §9 | ConversationManager のクラスの削除は別の作業 | クラスは 2026-11-28 に削除済み | 報告のみ |
| landscape §9 | Blueprint (ペルソナを作るときのひな形) は運用されていない | 作成と削除の API と画面が動いている | 報告のみ |
| landscape §9 | Fixture はテーブルが未実装 | `database/models.py:943` にテーブルがあり、使われている | 報告のみ |
| `docs/overview/in_flight.md` の実行記録テーブルの行 | v0.3 では、判断点、時間割、送信、反映 (outbox。実行記録テーブルの中の、実行した結果を外へ届ける段) の段は実行されない | 判断点と時間割は実行されない。移動、知覚、記憶の書き込みの outbox は v0.3 でも動く | 報告のみ |
| `docs/issues/untranslated_english_ui_labels.md` | コードの中の英語を grep する | 未翻訳の英語は、コードではなく `messages.json` の日本語の欄に残っている (画面の文言で 187 個) | 報告のみ |
| `docs/issues/main_py_child_process_signal_leak.md` | 行番号と、起動するプロセスの説明 | どちらも古い | 報告のみ |

---

## 4. 運用への接続 — 「触る前チェック」の対応表

CLAUDE.md の Continuous Refactoring 節に書かれている「Pre-work health check」(大きい変更に着手する前の確認) で引く表である。

| これから触るサブシステム | 先に見る指摘事項 | 準備のリファクタの目安 |
|---|---|---|
| SEA、スペル、Beat、停止ボタン | §3.1、§3.9 の S1〜S5、§3.11 (d) | 触る段のローカル変数を dataclass へ移す。テストの `MagicMock` に型を付ける |
| Chronicle の生成、見積もり、再生成 | §3.2、§3.9 の M1〜M3 | 計画の組み立てを一つの関数にする。`generate_chronicle` を別のモジュールへ移す |
| Metabolism、Sluice、履歴の復元 | §3.2、§3.9 の M4、M5、S6 | `SessionLifecycle` から、触る仕事を別のモジュールへ移す |
| 想起、記憶の DB の列 | §3.9 の M6、M7、§3.15 | 列を足す関数を一つにする |
| LLM クライアント、新しいプロバイダ | §3.14、§3.9 の L1〜L6、§3.3 | `tools=None` の意味を揃える。スキーマを整える関数を一つにする |
| LLM の使用量、費用の記録 | §3.9 の M8 | 共通の `record_client_usage` へ寄せる |
| チャット画面 | §3.4、§3.9 の F1〜F4 | テストを、切り出した先を import する形に変える。それから hook へ出す |
| グローバル設定の画面と API | §3.13、§3.9 の F5 | `config.py` の補助の関数を括り出す |
| 背景で動くジョブ (生成、取り込み) を足す | §3.9 の A1 | ジョブの状態を持つ辞書を一つにしてから足す |
| Playbook の保存、取り込み | §3.9 の A2 | 行を書く関数を一つにする |
| 建物、ペルソナ、ワールドエディタ | §3.5、§3.13、§3.9 の A5 | `manager/persona.py` の複製を消す。建物の更新を、DB からの読み直しに揃える |
| 自律行動、時間割 (v0.4) | §3.10、§3.9 の S6 | 動いている 3 つの関数を先に外へ出す |
| DB のスキーマ、データの移行 | §3.12、§3.9 の U1 | 起動のときの手順を一つの関数にして、コマンドラインと共有する |
| 起動、更新、setup のスクリプト | §3.12、§3.9 の U2、U3、§3.3 | 起動の前の確かめを、Python の一つの関数へ寄せる |
| テストを足す、テストの共通の仕組み | §3.11 | 本番のデータのフォルダから切り離す共通の仕組みと、共通の補助のコードを作ってから使う |
| マネージャへの機能の追加 | §3.5 | mixin ではなく、サービスに置く |

---

## 5. 単独でやれる小さな掃除

触る予定が無くてもやれる、挙動を変えない (か、ほぼ変えない) 作業を並べた。作業が止まっているときの候補である。**消す系の作業のうち、まはーの判断が要るものは §8 に分けた。**

1. `pyproject.toml` の `addopts` に `--ignore=test_fixtures` を足す (§3.11 (a))。
2. `ui_message` と `avatar_path_to_url` を、依存の無いモジュールへ移す (§3.3)。
3. `scripts.arasuji.build_arasuji_core.regenerate_entry_from_messages` を `sai_memory/arasuji/` へ移す (§3.9 の M2 の、置き場所だけの部分)。
4. `sea/runtime_llm.py:7144-7175` の実行されない分岐を消す (§3.7)。
5. `sea/runtime.py` の呼び出し元の無い 4 つのメソッドを消す (§3.7)。
6. `manager/persona.py` の `create_ai`、`delete_ai`、`get_linked_tool_ids` を消す (§3.5)。
7. `saiverse/saiverse_manager.py` と `manager/admin.py` の、呼び出し元の無い Playbook の 3 メソッドを消す (§3.7)。
8. `main.py` の使われていない関数、`global` の 4 つの名前、未使用の import を消す (§3.7)。
9. `llm_clients/gemini.py` の `_call_with_client` を消す (§3.7)。
10. スペルの結果の書式を、一つの関数か定数にする (§3.9 の S1)。
11. `sai_memory/arasuji/generator.py` と `sai_memory/memopedia/generator.py` の `_record_llm_usage` を、共通の `record_client_usage` の呼び出しに置き換える (§3.9 の M8)。
12. `llm_clients/openai.py` の `_add_additional_properties` を、`schema_utils` の関数の呼び出しに置き換える (§3.9 の L1。送る形が変わるので、実機で一度確かめる)。
13. `frontend` の、読み込まれていない 5 つのコンポーネントと、値の読まれない `isMobile` を消す (§3.7)。
14. 定義の無い CSS 変数を洗う検査を、`npm test` に入れる (§3.15)。
15. `get_user_conversation_state` を `saiverse/user_conversation.py` へ移す (§3.10)。
16. リポジトリ直下の `conftest.py` で、データのフォルダを一時フォルダへ向ける (§3.11 (b) の段階 1)。
17. BOM を外す。`ruff.toml` と `pyproject.toml` の設定を一つにする (§3.8)。
18. 文書のずれを直す (§3.16)。CLAUDE.md を含むので、まはーと決めてからやる。

---

## 6. 監査の途中で気づいた不具合 (リファクタとは別枠)

リファクタの対象を読んでいて気づいたものである。**不具合を探す監査ではないので、網羅していない。** 「確認済み」は、コードの読みで確かめたという意味で、動かして再現はしていない。

| 場所 | 内容 | 確認 |
|---|---|---|
| `api/routes/people/arasuji.py:1055-1090` | Chronicle の再生成を受け付ける API では、記憶の DB が無いときの確認がされていない。そのとき、後始末の `conn.close()` で別の例外が起き、元の例外が上書きされる。また、LLM による再生成が、イベントループの上でそのまま待たれる | 確認済み |
| `scripts/arasuji/build_arasuji_core.py:402-403` | Chronicle の再生成の処理では、ペルソナごとの記憶整理用モデルの設定が読まれていない (§3.9 の M2) | 確認済み |
| `api/routes/config.py:2028` | チャットからモデルの定義を保存する処理では、応答に入れる「上書きした」の値が、書き込みの後に求められている。上書きを指定すると、この値は常に真になる | 確認済み |
| `api/utils/enum_resolver.py:219` | `Tool` に無い属性 `NAME` を読む (列は `TOOLNAME`)。`Tool` の行が一つでもあると失敗する。いまは行が無いので、表に出ていない | 確認済み |
| `sea/auto_recall.py:898` | 自動想起の処理では、深掘り用のスペルとして `chronicle_read_detail` の名前がペルソナに示される。このツールはスペルとして公開されていない | スペルの指定が無いことは確認済み |
| `frontend/src/app/page.tsx:1951-1959` | 再接続のときだけ、履歴の読み込み済みの印が戻されない (§3.9 の F1) | 確認済み |
| `scripts/arasuji/build_arasuji_core.py:911-917` | コマンドラインでの Chronicle の生成に、チャンクごとの統合が無い (§3.9 の M1) | 確認済み |
| `discord_gateway/saiverse_adapter.py:139-143` | Discord の再同期の要求を受ける実装が、manager の側に無い。要求は、ログも出さずに捨てられる | 名前が 1 箇所にしか無いことは確認済み |
| `api/routes/people/summon.py:19-36` | 召喚の一覧から、特殊なペルソナ (Ruler など) が除かれない | 報告のみ |
| `saiverse/saiverse_manager.py:2104` | 建物の保存で、追加のプロンプトのファイルの欄を送らないと、メモリ上だけ空になる | 報告のみ |
| `manager/runtime.py:601-693` | Discord 経由の発言で、一人目のペルソナで LLM のエラーが起きると、同じ建物の二人目以降が応答しない可能性がある | 報告のみ |
| `sai_memory/unified_recall.py:1363` | キーワードの側の順位が、関連の強さではなく、処理した順と ID の順で決まる | 報告のみ |
| `sai_memory/perception_buffer.py:204-244` | 列を足す文の失敗が、全部黙って捨てられる。DB がロックされている起動では、列が足されないまま進みうる | 報告のみ |
| `llm_clients/nvidia_nim.py:344-346` | 構造化出力の JSON の文字列の前に、別の文字列を連結する | 報告のみ |
| `llm_clients/ollama.py:654-990` | ストリーミングの版では、引数 `tools` が一度も使われない (ツールの定義が LLM に送られない) | 報告のみ |
| `sea/runtime_llm.py:6536-6566` | ツールありで、ストリーミングしない経路で、スペルの無い本文が返ると、建物にも画面にも何も出さない (同梱の Playbook は、この経路を使っていない) | 報告のみ |
| `frontend/src/app/page.tsx:1355-1372` | 建物を素早く切り替えると、見出しが前の建物の名前になりうる | 報告のみ |
| `frontend/src/app/page.tsx:2770-2793` | 流れてくる発言に音声や動画が載ると、画像として描く | 報告のみ |
| `frontend/src/components/PeopleModal.tsx:141-145` | 共通のコンポーネント `ModalOverlay` から、iOS でスクロールを壊すとして撤去した書き方が、このファイルにはそのまま残っている | 報告のみ |

---

## 7. 読んで健全だと判断したもの

削ってはいけないもの、直す必要の無いものを明記する。

- **自律行動を止める仕組みの作り**: `saiverse/autonomy_wiring.py` の `is_autonomy_on` と、自律行動を止めている定数。止める判定が一箇所にまとまっている。
- **純粋な関数だけのモジュール**: `sea/eviction_plan.py`、`sea/session_window.py`、`frontend/src/lib/chatPolling.ts`、`vrmAvatarMath.ts`。
- **大きいが、一つの仕事をしているもの**: `saiverse/occupancy_manager.py` の `move_entity` (326 行)、`saiverse/reflex_judgment.py` の `_evaluate` (311 行)、`sea/auto_recall.py` の `run_auto_recall` (459 行)、`sai_memory/curation_ops.py` の `plan_split` (328 行)、`llm_clients/openai_codex.py` の `_iter_chunks` (310 行)、`saiverse_memory/persona_pack/importer.py` の `run`。
- **決め方が一本にまとまっているもの**: `saiverse/memory_weave_llm.py` (§3.9 の M2 は、これを通らずにモデルを決めている側の問題)、`llm_clients/exceptions.py`、`api/routes/people/utils.py`、`frontend/backend-origin.cjs`、`frontend/src/lib/useBuildingDetails.ts`。
- **`SAIVerseManager` の `__init__` と `start()` の分離**: 裏で動き続ける繰り返しの処理が、`start()` の一箇所だけで起動される。
- **`setup.bat` と `setup.sh`**: 手順の番号が揃っていて、共通の処理は Python に寄せてある。
- **テスト**: skip と xfail の 43 箇所は、全部が環境による条件で、理由が書いてある。撤去したものが戻っていないことを確かめるテストがある。
- **ルームビューのコンポーネントとモジュール**: `vrmAvatarEngine.ts`、`RoomView.tsx`。`page.tsx` との結合は、渡す値 4 つだけである。

---

## 8. まはーの判断が要るものと、着手の順番

### 8.1 まはーの判断が要るもの

1. **消してよいか**: 参照の無いスクリプト 11 本と古い方式の `build_memopedia_core.py` (§3.12 (d))、リポジトリの中から参照の無いツール 19 個 (§3.14)、どこからも起動されない Playbook 3 本 (§3.7)、memory_notes の一式 (§3.7)、`start_dev.sh` と `start_dev.ps1`。利用者が手で使っているかどうかを、リポジトリからは確かめられない。
2. **建物のツールの欄と、Blueprint の画面を外すか** (§3.7): 画面には出ているが、設定しても何も変わらない。
3. **キャッシュの期限を延ばす呼び出しは、v0.3 で動いていてよいか** (§3.10)。
4. **凍結した multi-city のコードを消すか** (§3.7): landscape §8 には「復活のときの参考のために残す」と書かれている。一方で、凍結のコメントには「復活のときは git から作り直す」と書かれている。
5. **古い版からの移行を、どこまで保つか** (§3.12 (c))。
6. **版を上げる手順の並びに、何もしない手順を手で足し続けるか** (§3.12 (b))。
7. **食い違っている複製を、どちらの挙動に揃えるか** (§3.9 の「食い違い: ある」の各行)。置き換えそのものは挙動を変えないが、揃える向きは挙動が変わる。

### 8.2 着手の順番についての考え

次の順が良いと私 (メティス) は考える。理由は、上から順に「小さくて、害を止める効果が大きい」からである。

1. §5 の 1 (`test_fixtures` を pytest から外す)。1 行の変更で、テストを回すだけでテスト用の環境のペルソナへ発言が送られることが無くなる。
2. §3.9 の M2 と、§6 の、Chronicle の再生成を受け付ける API の不具合。Chronicle の再生成という、利用者が押すボタンの挙動に関わる。
3. §5 の、消すだけの掃除 (4〜9、13)。読む人の誤解を減らす。
4. §3.16 の文書のずれ。次のセッションの私が、古い案内に従わないようにする。
5. §3.1、§3.2、§3.4 の準備のリファクタは、**そのサブシステムに次に触るとき**にやる。先にテスト側の準備 (§3.11 (d) と、§3.4 のテストの直し) を済ませる。

---

## 9. 今回の監査でやらないと決めたこと、範囲と限界

- **全面リファクタは勧めない。** 触る予定の無い場所を直しても、前に直したものがまた壊れていないかを確かめる手間だけがかかる。すべての直し方の案に「手を入れる目安」を付けたのはそのためである。
- **アーキテクチャの作り直しは提案しない。** 概念の設計 (landscape) と実装の対応は、§3.2 を除いて健全である。
- **挙動を変えない機械的な分割と、関数の移動を基本にした。** まはーとの共同のテストを増やす提案を避けた。
- **範囲の限界**: 9 体のサブエージェントは、担当の範囲の全部を読んではいない。巨大な関数は、構造をつかむ読み方をした。読んでいない主なものは、`sea/head_pipeline/` 配下、`sea/runtime_engine.py`、`sai_memory/arasuji/` の `bands.py`、`executor.py`、`alignment.py`、`saiverse/` の `day_scenario.py`、`feed_fetch.py`、`task_book.py`、`memory_atlas.py`、`scripts/snapshot.py`、`api/routes/` の `addon.py`、`providers.py`、`info.py`、`frontend` の `AddonManagerModal.tsx`、`MemopediaViewer.tsx`、`WorldEditor.tsx`、`CityMap.tsx` である。**読んでいないものは、「健全」とも判定していない。**
- **「報告のみ」の指摘事項は、メティスが確かめていない。** 行番号のずれや、取りこぼしがありうる。着手するときは、現場の行を読み直す。

## 経緯

- 2026-07-06: v1.0。初回の監査 (エア。使ったモデルは Fable 5)。
- 2026-07-22: §3.1 の Phase 0 と Phase 1 を実装した。内側の関数 `node` は 1,233 行になった。
- 2026-10-03: §3.3 のうち、`manager` から `scripts.import_playbook` への import を無くした。
- 2026-11-29: v2.0。再監査 (メティス)。読み取り専用のサブエージェント 9 体が担当の範囲を読み、メティスが主要な指摘事項を実物で確かめた。v1.0 の本文は git の履歴にある。
- 2026-11-29 (監査のあと、同じ日に直したもの。本文の該当の行は、監査の時点の記録としてそのまま残してある):
  - §5 の 1 (`pyproject.toml` の `addopts` に `--ignore=test_fixtures`) を入れた。pytest が集めなくなったのは `test_fixtures/test_api.py` の 8 件だけである。
  - §3.9 の M2 と §6 のうち、Chronicle の再生成を受け付ける API (`api/routes/people/arasuji.py` の `regenerate_arasuji_entry`) を直した。モデルは `saiverse.memory_weave_llm.resolve_memory_weave_config` で決める (ペルソナの設定 → 全体の設定)。同期の `def` にして、LLM を待つ間もイベントループを止めない。記憶の DB が無いときは 404 を返す。`scripts/arasuji/build_arasuji_core.py` の中の、環境変数だけでモデルを決める 2 行は、コマンドラインの経路のために残っている。
  - §3.10 と §8.1 の 3 (キャッシュの期限を延ばす呼び出し) は、まはーが「意図していない」と判断した。`day_plan.is_keepalive_allowed` が、lives の宣言されていない日 / ペルソナで False を返すように直した (別のブランチ `fix/keepalive-requires-life`。記録は `docs/issues/keepalive_runs_without_declared_life.md`)。
  - §6 の表に無かったもの: `tests/test_arasuji_regenerate.py` の `RegenerateSwapTest::test_concurrent_content_edit_during_generation_is_not_overwritten` は、このファイルだけを単独で回すと落ちる (ほかのテストと一緒に回すと通る)。何も読み込んでいない状態で `scripts.arasuji.build_arasuji_core` を import すると、循環 import で失敗するためである (§3.3 の循環)。直していない。
  - この監査で見つけた、media の URI がフォルダの外のファイルを指せる件は、v0.3.37 として直して発行した (`docs/overview/release_history.md`)。
- 2026-11-29 (リリース): 上の、pytest の収集の修正と Chronicle の再生成の修正は PR #540 で develop に入り、v0.3.38 のリリース用のブランチに載せた。PR の Codex の自動レビューで、再生成の呼び方の変更に合わせていなかった既存のテスト (`tests/test_arasuji_absorption.py` の `test_patch_and_regenerate_routes_hold_the_beat_lock`) を指摘されて直した。それまでの台帳の行は「ブランチ fix/audit-first-fixes にあり、develop 向けの PR に載っている」だった。
- 2026-11-29 (発行): 上の修正は v0.3.38 として発行した。台帳の、再生成の修正の行は「実機で再生成ボタンを押して確かめる」を残している (それまでの行は「リリース用のブランチ release/v0.3.38 に載っている。次 = まはーが main 向けの PR を確認してマージ」だった)。
- 2026-11-29 (本文の誤りの記録。まはーへの説明の途中で、実物と突き合わせて見つけた。本文は直していないので、ここを正とする):
  - §8.1 の 2 の「Blueprint の画面…設定しても何も変わらない」は誤り。何も変わらないのは、建物のツールの欄 (`Tool` と `BuildingToolLink`) だけである。Blueprint は、ペルソナのひな形を登録して、そこからペルソナを作る機能で、API (`api/routes/world.py` の `/blueprints` と `/blueprints/{id}/spawn`) と画面 (`WorldEditor.tsx`) が動いている。§3.16 の表の「作成と削除の API と画面が動いている」が正しい。
  - §3.14 と §3.7 (b) の「ツール 19 個が、リポジトリの中のどこからも参照されない」は、報告のみの所見で、当たっていないものが多い。`git grep` で確かめると、コードからの参照が 0 件なのは `invoke_phenomenon` と `update_working_memory` の 2 個だけだった。`memory_recall` は 18 のファイルから参照され、`calculate_expression` と `switch_active_thread` は、別の名前のファイル (`calculator.py`、`thread_switch.py`) の中の関数である。残りは、ツールどうしの説明文とテストからの参照があり、ペルソナから届くかどうかは一つずつ調べ直す必要がある。
  - §1 の 2 の「少なくとも 27 種類…そのうち 10 種類以上で」は、§3.9 の表の数と合っていない。表は 39 行で、「食い違い: ある」は 29 行である (M2 は同じ日に直したので、残りは 28 行)。
  - §8.1 の 4 (凍結した multi-city のコード): まはーは「いったん残して」と判断した。理由と、決める時期は `docs/overview/ideas.md` の「チュートリアル専用の City」の項にある。
- 2026-11-29 (§3.12 (d) と §5 のうち、スクリプトの削除): まはーが中身を確かめたうえで「消して」と判断した 11 本を削除した。`scripts/` の `chatlog_fix.py`、`reproduce_import_bug.py`、`update_from_github.ps1`、`fix_thread_timestamps.py`、`recover_spell_messages.py`、`build_memopedia_from_logs.py`、`organize_to_trunk.py`、`split_long_page.py`、`show_memopedia_context.py` と、リポジトリの直下の `start_dev.sh`、`start_dev.ps1` である。`scripts/memopedia/build_memopedia_core.py` は消していない。§3.12 (d) は「参照が無い」と書いているが、`scripts/build_memopedia.py` がこれを import していて、専用のテスト (`tests/test_build_memopedia_core.py`) もある。`scripts/run_upgrade_handler.py` と `scripts/test_addon_catalog_api.py` は、設計の文書に使い方が載っている開発用の道具なので、残した。
- 2026-11-29〜30 (§3.7 と §8.1 の 2): まはーの判断で、Blueprint と、DB の Tool の仕組みを削除した。Blueprint は「作り直す前提で消す」(ひな形から作る考えは `docs/overview/ideas.md` に残した)。消したのは、ワールドエディタの Blueprint タブと Tool タブ、建物の設定のツールの欄、`api/routes/world.py` の `/blueprints` と `/tools`、`manager/blueprints.py`、呼び出し元の無かった `execute_tool` (2 箇所) と `get_linked_tool_ids`、Playbook の引数の選択肢 `tools:*` (`api/utils/enum_resolver.py`。存在しない列を読んでいて、使っている Playbook は無かった)、表 `blueprint`・`tool`・`building_tool_link`・`ai_tool_link` である。既存の DB の表は、起動時の移行が中身ごと消す (`database/migrate.py` の `KNOWN_TABLE_DROPS`)。本番の DB の写しと、古い形のテスト用の DB の実際の起動の両方で、DB を丸ごと作り直す経路に落ちずに四つの表だけが消え、ほかの表の行数が変わらないことを確かめた。まはーの本番の DB では、四つの表はどれも 0 行だった。§3.16 の表の、CLAUDE.md と landscape §9 の 2 行は、これで食い違いが無くなった。
- 2026-11-29〜30 (この監査のあとで見つけて直したもの): LAN に公開しない既定の起動で、バックエンドが受け付ける Host を決まった名前に限った (`api/owner_auth.py` の `AllowedHostMiddleware`。決まりと理由は `docs/intent/audit_second_batch_hardening.md`)。
- 2026-12-09 (リリース): 上の Blueprint・DB の Tool 削除、Host 制限、未使用スクリプト削除は PR #542 で develop に入り、v0.3.39 のリリース用のブランチに載せた。それまでの台帳の行は「develop 向けの PR に載っている。次 = まはーが PR を確認してマージする。リリースのあと、スマホから Tailscale で画面が開けることと、ワールドエディタと Building の設定が動くことを実機で見る。」だった。
- 2026-12-09 (発行): 上の修正は v0.3.39 として発行した (発行の記録は `docs/overview/release_history.md`)。台帳の行は実機確認待ちへ差し替えた (それまでの行は「リリース用のブランチ release/v0.3.39 に載っている。次 = まはーが main 向けの PR を確認してマージする。リリースのあと、スマホから Tailscale で画面が開けることと、ワールドエディタと Building の設定が動くことを実機で見る。」だった)。
- 2026-12-18 (完了): 上の三つ (Blueprint と DB の Tool の仕組みの削除、LAN に公開しない起動で受け付ける Host を限る修正、使っていないスクリプトの削除) は、まはーが 2026-11-30 に「マージ完了、実機テストも特に問題なかった」と確かめている。それで、進行中案件の台帳 (`in_flight.md`) からこの案件の行を外した。外す前の行は、次にやることを「v0.3.39 で発行済み。次 = まはーが実機で、スマホから Tailscale で画面が開けることと、ワールドエディタと Building の設定が動くことを見る。」と書いていた。
