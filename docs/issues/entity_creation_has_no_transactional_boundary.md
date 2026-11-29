# ペルソナ生成が DB・インメモリ世界状態・PersonaCore を跨いだ一貫性を持たない

**ステータス: 未着手** (2026-08-09 起票。Wave 0 の Building ID 工事のレビューで浮上)

> 2026-11-29 追記: 下の本文が対象にしている二つの経路のうち、`BlueprintMixin.spawn_entity_from_blueprint` (`manager/blueprints.py`) は、Blueprint の削除と一緒に無くなった。残っている対象は `AdminService._create_persona` (`manager/persona.py`) だけである。本文は起票の時点の記録としてそのまま残す。

## 症状

`AdminService._create_persona` (`manager/persona.py`) と `BlueprintMixin.spawn_entity_from_blueprint`
(`manager/blueprints.py`) は、一つの「ペルソナが誕生する」という出来事を、性質の違う
四つの書き込みで組み立てている。

1. DB 行 (AI / Building / BuildingOccupancyLog / UserAiLink)
2. インメモリの世界状態 (`buildings` / `building_map` / `capacities` / `occupants` / `building_memory_paths` / `building_histories`)
3. `PersonaCore` の生成と `personas` / `persona_map` / `id_to_name_map` への登録
4. 建物イベント (到着メッセージ) とファイル保存

**この四つを一つの成功・失敗として扱う仕組みが無い。** どの順に並べても、途中で
失敗すれば「一部だけ起きた誕生」が残る。

## 経緯 — 順序を入れ替えても消えない

2026-08-09 のレビューで、両経路が **commit より前にインメモリ状態を書き換えて**
いたことが分かった。ID 衝突で commit が落ちると、DB は巻き戻るのにキャッシュは
巻き戻らず、**既存ペルソナの部屋と占有者を上書きした状態が残る**。これは実在の
正しい状態を壊すので、同日 commit を先に出す順序へ変えた。

次のレビューで、その裏返しが指摘された: commit 後に `get_model_provider` や
`PersonaCore` の初期化が失敗すると、DB に行が残ったままキャッシュに載らない。

順序の入れ替えは**どちらの穴を開けるかの選択**であって、穴を塞いではいない。
現在の並び (DB 先) を採っているのは、二つの壊れ方の重さが違うため:

- **旧 (キャッシュ先)**: 既存ペルソナの部屋と占有者が上書きされる = *正しい状態の破壊*
- **現 (DB 先)**: DB に行はあるがメモリには**部分的にしか**載らない = *孤児*。
  失敗した位置によって「DB のみ」「DB + Building キャッシュ」「DB + キャッシュ +
  personas への登録まで」と残り方が変わる (起草時に「メモリに載らない」と一律に
  書いたが不正確だった)

**孤児の回復は自動ではない (2026-08-09 訂正)。** 起草時に「再起動で自然に回復する」と
書いたが、これは楽観的すぎた。`_load_personas_from_db` は個別ペルソナのロード失敗を
握って `startup_warnings` に積むだけなので、回復するのは**元の失敗が一時的だった場合に
限る**。モデル設定の不備のように恒久的な原因なら、再起動しても同じ場所で落ちて未ロードの
まま残る。作成 API は失敗を返しているので、ユーザーから見ると「作成に失敗したのに DB には
居て、再試行すると重複エラー」という状態になり、手で消すまで抜けられない。

なお `create_persona` では `get_model_provider` / `PersonaCore` の失敗窓は
**この変更の前から commit の後ろ**にあり、順序変更が新設したものではない。

## 隣接して確認された共有状態の問題 (2026-08-09、レビュー第 7 巡)

作成だけでなく **reload でも** 同じ「誰が正本を持つか」の欠落がある。

- `_reload_buildings` は `buildings` / `building_memory_paths` を新しいオブジェクトへ
  差し替えていた。`CoreState` はこれらを参照で共有する設計なので、差し替えると
  manager 以外が古いまま取り残される。**同日 in-place 更新へ修正済み。**
- ただし `PersonaCore` は構築時に `{b.building_id: b for b in buildings}` で
  **自分の dict を作る** (`persona/core.py`)。参照共有ではないので、in-place に
  してもここには届かない。既存ペルソナからは新しい建物が見えず、削除された建物が
  残り続ける。**未解決** — 建物の増減を既存 PersonaCore へ伝える経路が無い。
- **2026-11-22 に分かったこと (ルームビューの実装中)**: 届かないのは建物の増減だけ
  ではない。`_reload_buildings` は Building オブジェクトを作り直すので、一度でも
  走った後は `persona.buildings[bid]` と `manager.building_map[bid]` が別の
  オブジェクトになる。`update_building` が書くのは `building_map` の側だけなので、
  `persona.buildings` を先に読む箇所は、その後に設定画面で変えた Building の
  名前とシステムプロンプトを、古いオブジェクトから読み続ける。コードで確認した
  読み手は、head の `sea/head_pipeline/sections/building.py` (`_resolve_building` —
  `persona.buildings` に ID があればそちらを使い、無いときだけ `building_map`)、
  `sections/common_prompt.py` (`persona.buildings` だけを読む。無ければ名前は ID、
  システムプロンプトは空)、`builtin_data/tools/get_system_prompt.py`・
  `get_building_messages.py`・`get_visual_context.py` の `_read_world`。
  実際にペルソナへ届く文章がどう変わるかは、実機では確かめていない。
  このうち `item_display_limit` (部屋の様子に出すアイテムの個数) だけは、
  同じ日に `get_visual_context.py` の `_read_item_display_limit` が
  `manager.building_map` から読む形に直した (画面とペルソナで見える範囲を
  食い違わせないため。`docs/intent/screen_avatar.md` 設計 5)。名前と
  システムプロンプトは**未解決のまま** — ペルソナに送る文章が変わる直しなので、
  ルームビューの変更には混ぜなかった。

この二つは「作成」ではなく「世界状態の正本と同期」の話だが、根は同じ (共有状態の
オーナーシップが決まっていない) なのでここに併記する。

## 直すときの論点

1. **本当に必要か**: 現状の残存リスクは「作成が途中で失敗し、再起動まで孤児が残る」。
   単一ユーザーのローカルアプリで、作成は手動操作。補償・再開機構を建てる前に、
   この頻度と実害で機構を持つ価値があるかを先に問う (CLAUDE.md 把握可能性: 例外処理が
   本体を覆い始めたら止まる)。
2. **供給源を減らす方向**: commit 後に失敗しうる処理 (モデル設定解決・PersonaCore
   初期化) を commit より前へ寄せ、DB 確定後は失敗しない処理だけを残す。機構を
   足さずに窓を狭める案。
3. **機構を建てる方向**: 生成を provisioning 状態として記録し、失敗時は補償削除か
   再開可能な状態にする。2 で足りない場合の選択肢。
4. **観測**: いずれを採っても、孤児が生まれたことを起動時に検出できるか
   (DB にあるが `personas` に載らない AI 行) は別途の問い。

## 検証の空白

`_create_persona` / `spawn_entity_from_blueprint` にはこのリポジトリに**統合テストが
1 本も無い**。2026-08-09 の修正 (私室 ID の衝突回避・commit 順序) はヘルパの単体
テストと Region 経路の統合テストでしか押さえられておらず、呼び出し側の配線は実機で
未確認。この issue に着手するなら、まずここに足場を作るのが先。

## 関連

- `docs/issues/building_id_no_charset_constraint.md` — この issue が浮上した工事
- `docs/intent/region.md` §3.1 — 同じ「出自を永続化していない」形の問題 (入口 Building)
