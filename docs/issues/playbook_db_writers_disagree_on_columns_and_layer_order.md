# Playbook を DB に書く処理が 5 つあり、書く列と、どのフォルダを優先するかが揃っていない

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の A2)

## 何が食い違っているか

Playbook は `saiverse.db` の `playbooks` テーブル (`database/models.py` の `Playbook`) に一行ずつ入っている。この行を書く処理が、次の 5 つある。

| 処理 | どこにあるか | いつ動くか |
|---|---|---|
| 起動のときの同期 | `saiverse/playbook_sync.py` の `sync_playbooks_from_files` | SAIVerse を起動するたび |
| 画面の世界編集 | `api/routes/world.py` の `create_playbook`、`update_playbook`、`import_playbook` | 利用者が世界編集で Playbook を作る・直す・JSON を貼り付けて取り込む |
| ペルソナのツール | `builtin_data/tools/save_playbook.py` の `save_playbook` | ペルソナが `save_playbook` を使う |
| 一括取り込みのコマンド | `scripts/import_all_playbooks.py` | 人がコマンドを打ったとき |
| 一括の取り込み直し | `manager/admin.py` の `reimport_all_playbooks` | 本体からは呼ばれていない (呼び出しはテスト `tests/test_playbook_scope.py` だけ) |

### 違い 1: 書く列

`playbooks` テーブルには、表示名 (`display_name`、`display_name_en`)、英語の説明 (`description_en`)、開発者モードのときだけ出す印 (`dev_only`)、必要な認証の一覧 (`required_credentials`)、出どころのファイルとその中身のハッシュ (`source_file`、`source_hash`) の列がある。

- 起動のときの同期と一括取り込みのコマンドは、これらを全部書く。
- ペルソナのツールは、表示名と英語の説明を書き、`source_file` と `source_hash` を空にする。`dev_only` と `required_credentials` は書かない。
- 画面の世界編集の三つの関数は、`name`、`description`、`scope`、`router_callable`、`user_selectable`、`nodes_json`、`schema_json` だけを書く。表示名、英語の説明、`dev_only`、`required_credentials`、`source_file`、`source_hash` は書かない。行を直すときは、もとの値がそのまま残る。新しく作るときは空になる。

### 違い 2: フォルダを読む順番 (どれを優先するか)

Playbook のファイルは、優先の高い順に、`~/.saiverse/user_data/<プロジェクト>/playbooks/public/`、`expansion_data/<アドオン>/playbooks/public/`、`builtin_data/playbooks/public/` に置ける (CLAUDE.md の「3 層」の決まり)。同じ名前の Playbook が複数の層にあるときは、優先の高い層のものが使われる。

- 起動のときの同期は、`saiverse/data_paths.py` の `iter_project_subdirs` でこの順に読み、同じ名前は最初に見つけたもの (優先の高いもの) だけを使う。
- 一括取り込みのコマンドの `_collect_default_playbook_dirs` は、`expansion_data` と `builtin_data` だけを、この順に読む。`user_data` は読まない。さらに、`--force` を付けると、フォルダを一つずつ読んで、同じ名前の行があれば上書きする。そのため、同じ名前の Playbook が `expansion_data` と `builtin_data` の両方にあると、後に読む `builtin_data` のもの (優先の低いもの) が行に残る。`--force` を付けないときは、すでにある行を上書きしないので、優先の高いものが残る。
- 一括の取り込み直し (`reimport_all_playbooks`) は、`get_all_data_paths` で集めたフォルダの下を `rglob("*.json")` で全部読み、すべてを `save_playbook` で書く。`public` 以外のフォルダも読む。

### 違い 3: 取り込むときに、JSON をどの形で保存するか

画面の世界編集の `import_playbook` は、JSON を Playbook の型 (`PlaybookSchema`) で読み直してから、その結果 (`parsed.dict()`) を `nodes_json` に保存する。起動のときの同期と一括取り込みのコマンドは、ファイルの JSON をそのまま保存する。型に無い項目は、前者では落ち、後者では残る、とコードからは読める。

## 利用者やペルソナから見て、何が起きるか

- 画面の世界編集で新しく作った Playbook や、JSON を貼り付けて取り込んだ Playbook は、表示名が空になる。JSON に `display_name` が書いてあっても、行には入らない。画面で Playbook の名前が表示名ではなく内部の名前で出る可能性がある (どの画面が表示名を使うかは確かめていない)。`dev_only` や `required_credentials` も入らないので、開発者用の Playbook が普段の画面にも出る、必要な認証の確かめが働かない、という可能性がある。
- 一括取り込みのコマンドを `--force` で打つと、アドオンが同じ名前で差し替えた Playbook が、組み込みのものに戻る。次に SAIVerse を起動すると、起動のときの同期が、ハッシュの違いを見てアドオンのものに戻す。だから、コマンドを打ってから次に起動するまでの間だけ、組み込みのものが使われる、とコードからは読める。`user_data` に置いた Playbook も同じで、コマンドは読まないが、同じ名前の組み込みのものがあれば、`--force` でそちらに上書きされる。
- 出どころのハッシュの扱いが処理ごとに違うことで、DB で直した Playbook が起動のときにファイルのものに戻る件は、[playbook_sync_overwrite_contract.md](playbook_sync_overwrite_contract.md) に書かれている。この issue の違い 1 は、その件の出どころの一つである。

## 揃え方の選択肢

1. **起動のときの同期の `_build_db_record` (ファイルの JSON から行の列を組み立てる関数) を、ほかの処理も使う。** 画面の世界編集とペルソナのツールも、同じ関数で列を組み立てる。`source_file` と `source_hash` をどうするかは、[playbook_sync_overwrite_contract.md](playbook_sync_overwrite_contract.md) の裁定に従う。利用者から見ると、どの方法で入れた Playbook も、表示名や開発者用の印が同じように入る。
2. **一括取り込みのコマンドが、起動のときの同期と同じ `_collect_file_playbooks` でファイルを集める。** 利用者から見ると、コマンドを `--force` で打っても、アドオンや `user_data` の Playbook が組み込みのものに戻らなくなる。
3. **使われていない `reimport_all_playbooks` を消す。** 本体から呼ばれていないので、利用者から見て変わることは無い。
4. **一括取り込みのコマンドを、起動のときの同期を呼ぶだけのものにする。** 2 よりも進んで、「ファイルから DB へ」の処理を一本にする。`--force` の意味 (ハッシュが同じでも書き直す) だけを引数で足す。

書き手の推奨は、1 と 4 と 3 を合わせてやることである。「ファイルから DB へ書く」処理は起動のときの同期に一本化し、「画面やペルソナが DB を直す」処理は列の組み立てだけを共通にする。ただし 1 は、[playbook_sync_overwrite_contract.md](playbook_sync_overwrite_contract.md) の「DB で直した Playbook を起動のときに上書きするか」の裁定が先に要る。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 5 つの処理が書く列は、上に書いたとおり。
- 一括取り込みのコマンドは、`expansion_data` を先に、`builtin_data` を後に読み、`user_data` を読まない。`--force` のときは、フォルダごとに同じ名前の行を上書きする。
- 起動のときの同期は、`user_data`、`expansion_data`、`builtin_data` の順に読み、同じ名前は最初のものだけを使う。
- `reimport_all_playbooks` の呼び出しは、本体のコードには無い。

確かめていないこと:

- どの画面が `display_name` を使って Playbook の名前を出しているか。`dev_only` と `required_credentials` がどこで読まれているか。
- JSON の `description` が言語ごとの辞書 (`{"ja": ..., "en": ...}`) になっている Playbook を、画面の世界編集の取り込みに貼り付けたとき、文字列の列に辞書を入れようとして失敗するか。起動のときの同期は、この形を `split_i18n_columns` で分けているが、世界編集の取り込みは分けていない。
- 実際の利用者の DB で、表示名が空の Playbook がどれだけあるか。
