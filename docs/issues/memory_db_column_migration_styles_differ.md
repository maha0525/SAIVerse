# 記憶のデータベースに列を足す書き方が場所ごとに違い、一か所では失敗の理由が隠れる

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の M7)

## 何が食い違っているか

ペルソナの記憶のデータベース (`memory.db`) は、古いバージョンで作られたものが利用者の手元に残っている。新しいバージョンで表に列が増えたときは、起動時や表を使う前に「その列が無ければ足す」処理 (`ALTER TABLE ... ADD COLUMN`) を実行して追いつかせる。規則は「列が無ければ足し、あれば何もしない。足せなかったら分かるようにする」である。

この処理の書き方が、`sai_memory/` の 6 ファイルで次のように分かれている。

| 書き方 | 場所 | 列が既にあるかの確かめ方 | 足すのに失敗したとき |
|---|---|---|---|
| 1. 列を読んでみて、失敗したら足す | `sai_memory/memopedia/storage.py` の `init_memopedia_tables`、`sai_memory/clips.py`、`sai_memory/memopedia/body_to_fragment.py` | `SELECT 列 FROM 表 LIMIT 1` が `OperationalError` になったら「列が無い」とみなす | 例外が呼び出し元へ出る |
| 2. 列の一覧を読み、無ければ足す | `sai_memory/memory/storage.py` の `_ensure_column`、`sai_memory/memory/entity_extractor.py` | `PRAGMA table_info` (表の列の一覧を返す SQLite の命令) | 例外が呼び出し元へ出る |
| 3. 列の一覧を読み、無ければ足す。「既にある」という失敗だけを無視する | `sai_memory/perception_buffer.py` の `ensure_perception_batch_columns` | `PRAGMA table_info` | 「duplicate column」(並行して誰かが先に足した) 以外は例外が出る |
| 4. まず足してみて、失敗は全部無視する | `sai_memory/perception_buffer.py` の `init_perception_buffer_table` | 確かめない | **`OperationalError` は理由を問わず `pass` で捨てる** |

確定 (`commit()`) の扱いも分かれている。`_ensure_column` と `clips.py` は足すたびに確定する。`body_to_fragment.py` は「呼び出し元がトランザクションを開いていないときだけ」確定する。`ensure_perception_batch_columns` は確定しない (呼び出し元に任せる)。

### 書き方 4 の中身

`init_perception_buffer_table` (ペルソナの記憶を開くとき `SAIMemoryAdapter` から呼ばれ、知覚のバッファの表を用意する関数) は、`perception_buffer` 表の 4 つの列 (`media`、`consumed_at`、`consumed_batch_id`、`ledger_outbox_id`) を次の形で足す。

```python
try:
    conn.execute("ALTER TABLE perception_buffer ADD COLUMN media TEXT")
except sqlite3.OperationalError:
    pass  # 既に存在する
```

コメントは「既に存在する」としか想定していないが、`OperationalError` は「database is locked」(ほかの処理が書き込み中) やディスクの問題でも出る。そのときも黙って次へ進む。

書き方 1 にも、似た弱さがある。`SELECT` が列の不在以外の理由 (ロックなど) で失敗しても「列が無い」とみなして `ALTER` に進む。ただし、その場合は `ALTER` もたいてい失敗して例外が出るので、失敗は隠れない。

## 利用者やペルソナから見て、何が起きるか

書き方 4 で列を足すのが失敗した場合、列ごとに結果が違う。

- `consumed_at`、`consumed_batch_id`、`ledger_outbox_id` は、すぐ後でその列に索引を作る (`CREATE INDEX`) ので、列が無ければそこで「no such column」の例外になり、記憶を開く処理が失敗する。失敗の理由は隠れるが、失敗そのものは表に出る。
- `media` (移動したときの部屋の画像などの添付) には索引が無い。列を足すのに失敗しても、記憶を開く処理は成功する。そのあと知覚をバッファに積むたび (`INSERT ... media ...`) に「no such column: media」で失敗する。本当の原因 (起動時に列を足せなかったこと) は、どのログにも残らない。

この影響を受けるのは、`media` 列が入る前の世代 (Phase 1a の時点) の `memory.db` を持ち、しかもその最初の起動の瞬間に列を足すのが失敗した利用者だけである。次の起動で再び足そうとするので、多くの場合は自然に直る。

もう一つ、読んだ範囲で気づいたことがある。`init_perception_buffer_table` は、`consumed_at` を足すのに成功したときだけ、旧世代の DB の一度きりの後始末 (`_reconcile_interrupted_two_phase_flush`) を実行する。`consumed_at` を足した直後に別の処理 (`consumed_batch_id` の追加や索引の作成) が失敗すると、`consumed_at` だけが既に足されて確定した状態で終わる可能性がある。次の起動では `consumed_at` が既にあるので、後始末が実行されない。これはコードの並びから考えたことで、試していない。

## 揃え方の選択肢

1. **書き方 4 を書き方 3 に揃える。** `init_perception_buffer_table` の 4 つの列を、`ensure_perception_batch_columns` と同じ「列の一覧を読み、無ければ足し、『既にある』以外の失敗は例外にする」形にする。利用者から見ると、列を足せなかったときは記憶を開く処理がその場で失敗し、原因がログに出る。今は黙って進んで後で別の形で失敗する場面が、最初の時点の失敗に変わる。
2. **列を足す共通の関数を一つ作り、6 ファイル全部がそれを呼ぶ。** `sai_memory/memory/storage.py` の `_ensure_column` が一番近い形を持っている。確定の扱い (足すたびに確定するか、呼び出し元に任せるか) を一つに決める必要がある。`body_to_fragment.py` のコメントにあるとおり、呼び出し元のトランザクションの途中で確定すると呼び出し元の巻き戻しが効かなくなるので、「呼び出し元がトランザクションを開いていないときだけ確定する」形が安全である。利用者から見た違いは選択肢 1 と同じで、それに加えて書き方 1 の「ロックの失敗を列の不在と取り違える」弱さも消える。
3. **今のまま置く。** 書き方 4 で隠れるのは、古い DB の最初の起動で、しかも列を足すのが失敗したときだけである。害が小さいと判断するなら、触らない選択もある。

書き手の推奨は選択肢 2 である。列を足す処理は今後も増え、書き方が 5 通りあると、新しく書く人がどれかを写すたびに弱い書き方が増える可能性がある。最低限としては選択肢 1 を行う。旧世代の DB の後始末が実行されなくなる可能性 (上に書いたもの) は、列を足す処理を直すときに、後始末を実行するかどうかの決め方を「列を今足したか」以外の印に変えるかどうかを、あわせて検討するとよい。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 上の表の 6 ファイルの書き方と、確定の扱い。
- `init_perception_buffer_table` が 4 つの列で `except sqlite3.OperationalError: pass` を使うこと。`consumed_at`・`consumed_batch_id`・`ledger_outbox_id` には直後に索引を作り、`media` には作らないこと。
- 知覚をバッファに積む `INSERT` が `media` 列を含むこと。
- `init_perception_buffer_table` は `saiverse_memory/adapter.py` から呼ばれること。

確かめていないこと:

- この失敗が実際に利用者の環境で起きたことがあるか。
- `consumed_at` を足した直後の失敗で、旧世代の DB の後始末が実行されなくなるかどうか (試していない)。
- 書き方 1 の `SELECT` がロックで失敗し、`ALTER` が成功してしまう組み合わせが実際にありうるか。
