# `python database/migrate.py` を手で実行したときと、SAIVerse の起動のときとで、DB の移行の手順が違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の U1)

## 何が食い違っているか

DB の形 (`database/models.py` の表と列) が変わったとき、既存の DB をそれに合わせる「移行」の手順が、2 か所に別々に書かれている。

1. **起動のとき** (`main.py` の起動の処理の中)。
   - まず `backup_saiverse_db(db_path, kind="pre_upgrade")` で、確かめつきのバックアップを取る。
   - `needs_migration` (DB とモデルの列が違うかを調べる関数) が差分を見つけたら、先に `try_additive_migration` (表や列を足すだけで済む差分を、DB ファイルを作り直さずに当てる関数) を試す。それで片付かない (列の削除や型の変更がある) ときだけ、`migrate_database_in_place` (DB ファイルを丸ごと作り直す関数) に落ちる。
   - その後、`backfill_track_short_ids` と `backfill_item_short_ids` を呼ぶ。
   - 差分の有無にかかわらず、毎回、次の処理を呼ぶ: `rewrite_addon_file_paths_in_db`、`backfill_day_plan_refs`、`backfill_schedule_instance_tokens`、`backfill_city_display_names`、`backfill_desire_stage_normalization`、`backfill_session_anchors`、`backfill_session_head_snapshots`、`ensure_active_occupancy_unique`、`ensure_region_entrance_unique`、`ensure_feed_tables`、`ensure_episode_inheritance_table`、`ensure_task_book_table`、`ensure_runtime_alerts_table`、`migrate_deadline_tasks_to_task_book`、`drop_empty_legacy_note_tables`、`ensure_building_memory_tables`、`run_startup_system_notice_migration`。

   ```python
   if needs_migration(str(db_path)):
       if try_additive_migration(str(db_path)):
           ...
       else:
           migrate_database_in_place(str(db_path))
       backfill_track_short_ids(str(db_path))
       backfill_item_short_ids(str(db_path))
   ```

2. **コマンドラインで実行したとき** (`database/migrate.py` の末尾の `if __name__ == "__main__":`)。
   - 差分があれば (または `--force` を付ければ)、**いきなり** `migrate_database_in_place` を呼ぶ。`try_additive_migration` は試さない。
   - 起動のときに毎回呼ばれる上の処理は、どれも呼ばない。
   - 起動のときの `pre_upgrade` のバックアップは取らない (`migrate_database_in_place` が、元のファイルを `〜.bak` へ動かすことで、自分のバックアップを残す)。

   ```python
   if not args.force and not needs_migration(db_path):
       logging.info("スキーマに変更はありません。マイグレーションは不要です。")
   else:
       migrate_database_in_place(db_path)
   ```

`migrate_database_in_place` の中にも、作り直したあとに走る処理の一覧 (`_migrate_interaction_mode_to_autonomy_enabled` から `_migrate_track_tasks_json_to_persona_task` までの 10 個) がある。これは起動のときに作り直しへ落ちた場合にも走るので、二つの経路で共通である。

## 利用者やペルソナから見て、何が起きるか

利用者が普通に使う経路 (起動、更新) からは、コマンドラインの経路は呼ばれない。更新の処理 (`update.bat`、`update.sh`、`scripts/self_update.py`) も、このコマンドを呼んでいない。したがって、いま利用者やペルソナに出ている害は無い。

影響を受けるのは、開発の中でこのコマンドを使ったときである。

- **確かめた結果が、利用者の環境での結果と違う。** CLAUDE.md は、DB の形を変えたら、DB の写しに対して `python database/migrate.py --db <写しのパス>` で試すように勧めている。しかし、利用者の環境では、列を足すだけの変更は `try_additive_migration` で当たり、その後に起動のときの処理が続く。コマンドで試しても、確かめられるのは「丸ごと作り直す」経路だけで、列を足すだけの経路と、起動のときの処理は確かめられない。
- **列を足すだけの変更でも、DB ファイルが丸ごと作り直される。** 丸ごと作り直す経路には、`database/models.py` に無い表を中身ごと消す欠陥がある ([full_rewrite_migration_drops_unmanaged_tables.md](full_rewrite_migration_drops_unmanaged_tables.md))。起動のときは列を足すだけならこの経路に落ちないが、コマンドで実行すると落ちる。
- **作り直した直後の DB に、起動のときに作られるものが無い。** 例えば、`ensure_active_occupancy_unique` が作る一意の索引 (`main.py` のコメントに「index は全書換 migration 後もここが再作成する」とある) は、コマンドで作り直した直後には無く、次に起動したときに作られる。

## 揃え方の選択肢

1. **起動のときの手順を一つの関数にまとめ、起動とコマンドの両方がそれを呼ぶ。** 例えば `database/migrate.py` に「起動のときの移行を全部行う関数」を置き、`main.py` とコマンドラインの両方から呼ぶ。コマンドで試した結果が、利用者の環境での結果と同じになる。`--force` を付けたときだけ、丸ごと作り直す経路を必ず通す、という分け方もできる。
2. **コマンドラインの経路を、起動のときと同じ順番 (列を足すだけの経路を先に試す) にだけ揃える。** 毎回呼ばれる処理の一覧は `main.py` に残す。変更は小さいが、毎回呼ばれる処理の一覧はコマンドでは確かめられないまま残る。
3. **コマンドラインの経路はそのままにして、CLAUDE.md の勧め方を直す。** DB の形の変更を確かめるには、写しの DB を使った隔離環境で起動して確かめる、と書き換える。コードは変わらないが、コマンドが丸ごと作り直す経路を通ることは残る。

推奨は 1。起動の手順を一か所に置けば、コマンドで試したことがそのまま利用者の環境の結果の証拠になる。CLAUDE.md の文も、選んだ揃え方に合わせて同じ変更の中で直す必要がある。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- コマンドラインの経路 (`database/migrate.py` の末尾) と、起動のときの経路 (`main.py`) は、上に書いたとおりである。
- `migrate_database_in_place` の中の、作り直したあとに走る 10 個の処理は、二つの経路で共通である。
- `update.bat`、`update.sh`、`scripts/self_update.py` を含む、リポジトリの中の `.bat`、`.sh`、`.py`、`.ps1` のファイルで、`database/migrate.py` をコマンドとして実行している場所は無かった (`database/seed.py` の案内の文に、このコマンドが書かれている)。

確かめていないこと:

- コマンドで作り直した DB を、そのまま起動したときに、起動のときの処理で全部が元どおりにそろうか (実際には動かしていない)。
- 開発者や Claude が、過去にこのコマンドで DB の形の変更を確かめ、それを証拠として扱った例があるか。

## 経緯

- 2026-11-30: 廃止した表を消す仕組み (`database/migrate.py` の `KNOWN_TABLE_DROPS`) を入れたことで、この食い違いが出る場面が一つ増えた。廃止した表 (`tool`・`building_tool_link`・`ai_tool_link`・`blueprint`) が残っている DB では、`needs_migration` が差分ありと答える。起動のときは `try_additive_migration` が表を消すだけで終わるが、コマンドラインで実行すると、表を消すためだけに DB ファイルが丸ごと作り直される。本番の DB の写しで両方を実行して確かめた (起動のときの経路は、ほかの表の行数も形も変わらなかった。コマンドラインの経路は、行数の合計は変わらなかったが、下の issue に書いた二つの表が消えた)。
