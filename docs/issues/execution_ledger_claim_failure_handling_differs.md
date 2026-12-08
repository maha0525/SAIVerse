# 実行の記録テーブルが読み書きできないとき、Chronicle の生成だけが記録なしで先へ進み、ほかの処理は止まる

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の S6)

## 何が食い違っているか

`execution_ledger` (`saiverse/execution_ledger.py` の `ExecutionLedger`。同じ処理が二重に走らないように、処理ごとに一行を書く記録テーブル) を使う処理は、どれも次の三つの手順を踏む。

1. `claim_execution` で行を取る (同じ鍵の行がもう走っていれば、走らせない)。
2. `try_mark_running` で、その行を「実行中」にする (同時に二人が取ったときに、一人だけが勝つ)。
3. 途中で抜けるときは、`abandon_prepared` (まだ実行中になっていない行だけを「失敗」にする) で行を手放す。

この手順を、処理ごとに呼ぶ側がそれぞれ書いている。読んだ範囲は、`saiverse/day_plan.py` (ライフの境目、時間割のコマの発火)、`saiverse/schedule_manager.py` (スケジュールの発火)、`saiverse/autonomy_wiring.py` と `saiverse/judgment_points.py` (判断点)、`sea/sluice.py` の 3 箇所 (Sluice の記憶の整理)、`sea/session_lifecycle.py` (Chronicle の生成)、`saiverse/occupancy_manager.py` (移動) である。

コードを読んで確かめた違いは次のとおり。

### 違い 1: `claim_execution` が例外を投げたときの扱い

- `sea/session_lifecycle.py` の Chronicle の生成は、例外を受け止めて、記録なしで生成を続ける。

  ```python
  except Exception:
      LOGGER.warning("[metabolism] ledger claim failed; proceeding without claim", exc_info=True)
      execution_id = None
  ```

- `sea/sluice.py` の 3 箇所、`saiverse/day_plan.py`、`saiverse/schedule_manager.py` は、`claim_execution` の例外を受け止めない。例外はそのまま呼び出し元へ上がり、その回の処理は走らない。

### 違い 2: 「実行中」にする前の失敗のあとの片付け

- `saiverse/occupancy_manager.py` の `move_entity` は、`mark_running` が失敗したら `abandon_prepared` で行を手放してから抜ける (コメントに「prepared 孤児を残さない」とある)。
- `sea/head_pipeline/integration.py` と `sea/head_pipeline/notify.py` (ペルソナへの状態の知らせ)、`saiverse/dynamic_state.py` (部屋に入ったときの知らせ) は、`begin_execution` のあとに `mark_running` を呼ぶが、失敗したときに行を手放さない。行は「準備済み」のまま残る。準備済みの行を回収する処理 (`saiverse/execution_ledger_wiring.py` の `_collect_prepared_judgments` など) は、判断点とスケジュールの種類の行しか見ないので、これらの行は回収されない。

### 違い 3: 「記録テーブルが無い」ときの分岐

`getattr(manager, "execution_ledger", None)` で記録テーブルを取り、無ければ記録なしで動く分岐が、`saiverse/autonomy_wiring.py` (2 箇所)、`saiverse/schedule_manager.py` (2 箇所)、`sea/beat_gate.py`、`sea/session_lifecycle.py`、`sea/sluice.py`、`saiverse/judgment_points.py`、`builtin_data/tools/judgment_finalize.py` にある。

`SAIVerseManager` は起動のときに必ず `build_execution_ledger` で記録テーブルを作り (`saiverse/saiverse_manager.py`)、`build_execution_ledger` には記録テーブルを作らない経路が無い。だから、本番ではこれらの分岐には入らない。テストで、記録テーブルを持たない作り物の manager を使うときにだけ入る。

## 利用者やペルソナから見て、何が起きるか

- 違い 1 と違い 2 は、記録テーブルのある `saiverse.db` が読み書きできない (ファイルのロック、ディスクの不具合など) ときにだけ表に出る。そのとき、Chronicle の生成は、二重に走るのを防ぐ記録なしで LLM を呼ぶ。同じ範囲の Chronicle を作る LLM 呼び出しが二回走ると、料金が二回かかる可能性がある。コードのコメントは、二重の料金は Chronicle の側の「作り済みの範囲を飛ばす」処理 (`source_ids`) で防ぐ、と書いているが、通しでは確かめていない。Sluice などほかの処理は、その回は動かず、次の機会に再試行される。
- 違い 2 で残る「準備済み」の行は、利用者からは見えない。行が溜まるだけで、ほかの処理を止めるかどうかは確かめていない。
- 違い 3 は、本番では動かないコードである。

## 揃え方の選択肢

1. **Chronicle の生成も、ほかの処理と同じく、記録テーブルが読み書きできないときは止める。** 利用者から見ると、データベースの不具合の間は Chronicle が作られず、直ってから作られる。二重の料金の可能性は無くなる。
2. **ほかの処理も、Chronicle と同じく、記録なしで先へ進める。** 利用者から見ると、データベースの不具合の間も処理が動くが、二重に走る可能性が増える。Sluice は記憶を書き換える処理なので、二重に走ると記憶の整理が二回入る可能性がある。
3. **三つの手順を一つの関数にまとめ、例外のとき・負けたとき・途中で抜けるときの扱いを一箇所で決める。** 違い 2 の片付けも、その関数が必ずやる。違い 3 の分岐は、テストの側に本物の記録テーブルを用意して、本体から消す。

書き手の推奨は 3 で、例外のときの扱いは 1 (止める) にすることである。記録テーブルは「二重に走らない」ことを守るためにあり、それが読めないときに走らせると、守るはずのものが守られない。ただし Chronicle の生成だけが記録なしで進むように書かれたのが意図的な判断だったかは、コードのコメントからは読み取れなかったので、オーナーに確かめてほしい。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 違い 1、違い 2、違い 3 の場所と動きは、上に書いたとおり。
- `SAIVerseManager.__init__` は `self.execution_ledger = build_execution_ledger(self)` を無条件に実行する。
- 監査の表が「前後の処理をまとめた関数が 3 種類」と書いた三つのうち、`saiverse/autonomy_wiring.py` の `_release_claimed_seat` は、`saiverse/judgment_points.py` の `_abandon_seat` をそのまま呼び、戻り値を判断点の結末の言葉に置き換えるだけである。規則としては 2 種類である。
- 残る `saiverse/execution_ledger_wiring.py` の `_abandon_prepared_row` は、`abandon_prepared` が False を返したとき (別の処理が先に行を取ったとき) に True を返す。`_abandon_seat` は同じとき False を返す。前者は「回収するべき準備済みの行がもう無い」、後者は「代わりの処理を走らせてはいけない」を答えていて、聞いていることが違うので、食い違いではないと書き手は判断した。

確かめていないこと:

- データベースが読み書きできないときに、実際に Chronicle が二重に作られるか。
- 違い 2 で残る準備済みの行が、何かの数え方や一覧に影響するか。
- 監査の表は「2026-09-26 の監査には『全部片付けた』と書かれている」と書いていた。`docs/audits/2026-09-26_safety_layer_bloat/README.md` が撤去したと書いているのは、記録テーブルなしで動く「並行の実装」(移動の `_move_entity_legacy` などの、約 400 行の別の処理) であり、上の違い 3 の小さな分岐のことではない。同じ文書は、`judgment_finalize` の `_resolve_tracked_ledger` の分岐を「残る候補 (要裁定)」として挙げている。
