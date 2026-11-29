# コマンドラインで Chronicle を作り直すと、途中で上位の要約が作られず、後半のあらすじが古い流れを見られない

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の M1)

## 何が食い違っているか

Chronicle を作る処理には、アプリの中で動く経路と、コマンドラインで動かす全量の作り直しのスクリプトの二つがある。どちらも、一次あらすじ (レベル1) を作る計画は同じ関数の列で組み立てている。計画の組み立てそのものは、二つの経路で同じだった。食い違っているのは、計画を実行するときに「上位の要約 (レベル2 以上) への統合」をいつ挟むかである。

この規則は [`docs/intent/arasuji_levels.md`](../intent/arasuji_levels.md) に、2026-09-03 のまはーの設計決定として書かれている。要点は次のとおりである。

- 一次あらすじを 1 チャンク作るたびに、上位の要約への統合を挟む。走行の最後にもう一度呼ぶ。
- 理由: 各チャンクを作るときに LLM に渡す「これまでの流れ」は、確定済みのあらすじを新しい側から最大 20 件たどって作る。近い過去はレベル1、遠い過去はレベル2 以上で読むので、階層があって初めて 20 件で全史を覆える。統合を最後に一度だけにすると、大量の作り直しの後半のチャンクは直前 20 件のレベル1 しか見えない。
- 走行全体の統合の回数の上限は、確認のときに表示した件数で、統合の**試行回数**で数える (成功数ではない)。

### アプリの中の経路 (規則どおり)

`sea/session_lifecycle.py` の `generate_chronicle` (Metabolism・記憶の整理・要約漏れの修復から呼ばれる、Chronicle 生成の本体) は、`execute_plan` (計画のチャンクを順に LLM で要約して保存する関数、`sai_memory/arasuji/executor.py`) に `after_chunk` (チャンクが一つ確定するたびに呼ばれる処理) を渡している。

```python
exec_result = execute_plan(
    plan, client, adapter.conn,
    ...
    after_chunk=lambda done, total: _consolidate("after_chunk"),
)
```

`_consolidate` は `run_band_overflow` (上位の要約への統合を実行する関数、`sai_memory/arasuji/bands.py`) を呼び、`stats["attempts"]` (LLM に届いた試行の数) で予算を減らす。

### コマンドラインの経路 (規則から外れている)

`scripts/arasuji/build_arasuji_core.py` の `run_cli` (コマンドライン `python scripts/build_arasuji.py <persona_id>` の本体) は、`execute_plan` に `after_chunk` を渡していない。

```python
exec_result = execute_plan(
    plan, client, conn,
    persona_id=args.persona_id,
    include_timestamp=not args.no_timestamp,
    progress_callback=progress_callback,
    batch_callback=batch_callback,
)
```

`execute_plan` の `after_chunk` の既定値は `None` なので、チャンクの合間には統合が一度も起きない。統合は、全チャンクを作り終えた後の `while` の繰り返しでだけ起きる。

もう一つ違いがある。コマンドラインの繰り返しは、予算を `run_band_overflow` の戻り値 (確定した数) で減らしている。`stats` を渡していないので、失敗した試行は予算に数えられない。`run_band_overflow` は 1 回の呼び出しの中で失敗すると止まるので、超過は呼び出しの回数ぶんまでに限られるが、規則 (試行回数で数える) とは違う。

## 利用者やペルソナから見て、何が起きるか

この経路を使うのは、コマンドラインで Chronicle を作り直す人である。ログのインポートのスクリプト (`scripts/import_chatgpt_conversations.py` など) は、取り込み後の作り直しにこのスクリプトを案内している。

数千通から数万通の会話をこのスクリプトで一度に作り直すと、次のことが起きる。

- 前半のチャンクは、まだ確定済みのあらすじが少ないので、影響が無い。
- 確定済みのレベル1 が 20 件を超えた後のチャンクは、「これまでの流れ」として直前の 20 件のレベル1 だけを受け取る。それより前の出来事は LLM に渡らない。そのため、後半の一次あらすじは、遠い過去の人間関係や出来事を踏まえない文になる可能性がある。
- 上位の要約は、最後にまとめて作られる。できあがった Chronicle の階層の形はアプリの経路と同じになる可能性が高いが、一次あらすじの本文は、アプリで同じ量を作った場合と違うものになる。

ペルソナがこの Chronicle を読むのは、提示コンテキストや想起を通してである。後半のあらすじに長い流れが反映されていないことは、ペルソナが自分の過去を思い出すときの手がかりが薄くなるという形で現れうる。画面にエラーは出ない。

## 揃え方の選択肢

1. **コマンドラインをアプリの経路に揃える。** `run_cli` から `execute_plan` に `after_chunk` を渡し、チャンクごとに `run_band_overflow` を呼ぶ。予算は `stats["attempts"]` で数える。利用者から見ると、作り直しの途中でも上位の要約が育ち、後半のあらすじが遠い過去を踏まえるようになる。確認のときに表示する統合の件数 (見積もり) は、今と同じ関数で数えているので変わらない。
2. **アプリの経路をコマンドラインに揃える (最後に一度だけ統合する)。** 規則 (2026-09-03 のまはーの設計決定) を取り消すことになる。2026-07-21 の移行でこの挟み込みが落ちて回帰した経緯があり、その状態に戻すことになる。
3. **統合の挟み方を一つの関数にまとめ、二つの経路がそれを呼ぶ。** 中身は選択肢 1 と同じ動きになる。違いは、今後どちらか片方だけが直される余地がなくなることである。アプリの `_consolidate` には、レート制限のときに止める処理や、キャンセルの確認、抽出の失敗の集計も入っているので、どこまでを共通にするかを決める必要がある。

書き手の推奨は選択肢 3 である (動きは選択肢 1)。この食い違いは、intent が「直したものがまた壊れた」と書いた回帰が、もう一つの経路に残っているものである。片方ずつ直す形では、また同じことが起きる。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- `scripts/arasuji/build_arasuji_core.py` の `run_cli` の `execute_plan` 呼び出しに `after_chunk` が無いこと。
- `sea/session_lifecycle.py` の `generate_chronicle` が `after_chunk` で `_consolidate` を呼び、`stats["attempts"]` で予算を減らしていること。
- コマンドラインの最後の繰り返しは、`run_band_overflow` の戻り値 (確定数) で予算を数え、`stats` を渡していないこと。
- 計画の組み立て (`plan_alignment`、`split_plan_for_absorption`、`plan_absorption`、`merge_standalone_chunks`) は、`generate_chronicle`、`sai_memory/arasuji/estimate.py`、`run_cli`、`sea/coverage_repair.py` の `_resolve_uncovered_tail` で同じ関数を呼んでいること。違いは、アプリの経路だけが要約してよい上限の位置で候補を絞ること、提示中の要約を短チャンクの統合から外すこと、窓が読むスレッドを渡すことで、コマンドラインはオフラインで動く前提のため、これらを意図して持たない (コードのコメントにそう書かれている)。

確かめていないこと:

- 実際にコマンドラインで大量の作り直しをしたとき、後半のあらすじの質がどれだけ落ちるか。比べた記録は無い。
- 「これまでの流れ」が 20 件である点は、intent の記述と `generate_chronicle` のコメントによる。`context.get_episode_context_for_timerange` の本体は今回読んでいない。
