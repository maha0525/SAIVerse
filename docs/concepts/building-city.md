# Building / City

> 開発者向け概念リファレンス。**全体の位置づけ**は [landscape §2](../overview/landscape.md) を参照。旧版は [`legacy/city-building.md`](legacy/city-building.md)。

## 一言で

会話・活動が生じる場（= ユーザーから見えるチャットUI）が **Building**、複数の Building をまとめる運行インスタンス（一つの「世界」）が **City**。

## 役割

### Building = 共有メッセージ場

Building は**ユーザーから見えるチャットUI そのもの**であり、[Persona](persona.md) の発言（[Beat](beat.md) の表示用）もユーザーの発言も、すべてここに積まれることで**そこに居る他者（他ペルソナ・ユーザー）に感知される**——いわば**複数主体の共有メッセージ場（共有黒板）**。

各 occupant は Building の未読メッセージを自分の [Session](session.md)（短期記憶）に読み込む。これにより:

> **Building（公共の場） ⇄ Session（各自の私的な短期記憶）** が対をなす。

### City = 一つの世界

City は User が運営する一つの「世界」。複数の Building をまとめ、UI / API を公開するポートを持つ。

## 仕組み

### Building の属性（`Building` テーブル）

- 所属 City
- `CAPACITY`（収容数上限。[OccupancyManager](../overview/landscape.md) が enforce）
- `SYSTEM_INSTRUCTION`（システムプロンプト）
- `AUTO_INTERVAL_SEC`（旧自動 pulse 間隔。API・DB 互換のため残置し、現行の駆動には使わない。設定 UI からは撤去し、他項目を保存するときも既存値を保持する）
- `PHYSICAL_VESSEL_ID`（物理デバイスに紐付く Vessel Building の場合 → [Item](item.md)）

### City の属性（`City` テーブル）

- `CITY_SLUG`（**内部の識別子**。ASCII 英数字とアンダースコアのみ。起動引数・`user_room` の BUILDINGID・ペルソナ ID・建物ログの保存先フォルダ・二重起動チェックのキーが、すべてこの文字列から組み立てられる。**City 作成後は変更できない**）
- `CITYNAME`（**表示名**。自由な文字列で一意性を要求しない。画面の見出し・一覧に出る）
- `DESCRIPTION`（街の説明文）
- `UI_PORT` / `API_PORT`（UI / API 公開ポート）
- オンラインモードフラグ
- `LAST_KNOWN_VERSION`（バージョン認識機構。アップデート時の状態移行を追跡）

識別子と表示名を分ける理由・不変条件・移行の経緯は [`intent/city_identity.md`](../intent/city_identity.md)。**`NAME` が付く列は表示名**（`BUILDINGNAME` / `AINAME` と同じ規則）。

### Building ID（内部の識別子）

`BUILDINGID` は、会話ファイルのフォルダ名（`~/.saiverse/cities/<city>/buildings/<building>/`）・URL・`saiverse://` リンクの一部としてそのまま使われる。**フォルダ名や URL を壊す文字を含めない**。新しく作る部屋の ID は、作成時の検査で ASCII 英数字と `_` `-` だけに限られる（`manager/ids.py`）。部屋の名前は `BUILDINGNAME` が持つ。

v0.3.0 より前に作られた部屋は、ID にそうした文字を含むことがある（表示名「2/28」→ `2/28_city_a`）。こうした部屋は起動時に、次の文字をそれぞれ `_` に置き換えた ID へ付け替えられる（`saiverse/building_id_repair.py`）: フォルダ名に使えない文字（`/` `\` `:` `*` `?` `"` `<` `>` `|`）、URL の区切りになる `#` `%`、制御文字、末尾のドットと空白。日本語と全角の文字は変えない。表示名は変わらない。

付け替えは DB の部屋を指す欄・JSON の欄（値の完全一致だけ）・会話ファイルのフォルダに加えて、ペルソナの記憶のファイル（`~/.saiverse/personas/<id>/memory.db`）の機械が読む印も書き換える — 部屋の様子の記録のキー `building:<ID>` とパッケージの束 (bundle) の部屋 ID（および差分の基準となる比較用ハッシュ `base_digest`）、写した会話の目印 `building_msg_ref`。ペルソナが読む文面と添付は書き換えない。書き換える前に、そのペルソナの記憶のファイルを `~/.saiverse/backups/building_id_repair/<日時>/` へ複製する。どの ID をどう変えたかは `~/.saiverse/cities/<city>/building_id_renames.json` に残る。付け替える欄の一覧と経緯は [issue](../issues/archive/building_id_contains_path_separator.md)。

**部屋を消したときも、同じ仕組みで ID を空ける**（`saiverse/building_retirement.py`、2026-09-29）。部屋を消しても、そこで交わされた会話の記録は残す（FLOW-15）。ただし部屋の ID は使い回される（日本語名は空いている最小の番号、英語名は名前から決まる）ので、消した部屋を指して残るもの — 会話、ペルソナごとの「その部屋の前回状態のキャッシュ」、部屋専用の Playbook、予定表などの中の部屋 ID、ペルソナの記憶のファイルの機械が読む印、部屋のフォルダ — を全部、二度と使われない特殊な ID `deleted_<元の ID>_<YYYYMMDDHHMMSS>` へ付け替える。元の ID は空き、同じ ID の新しい部屋には何も戻らない。`deleted_` で始まる ID は、建物を作る経路のどれ（建物の作成・ペルソナの私室・設計図から作る私室・Region の自動の入口）も新しい部屋に付けない（`BuildingIdAvailability` の一つの規則）。記憶の印とフォルダの付け替えが削除の場で済まなかったときは、次の起動時に続きを行い、それまで元の ID は同じ規則で新しい部屋に使わない。フォルダは消した部屋の City の置き場と、City の置き場ができる前の置き場からだけ移す。複製の置き場は `~/.saiverse/backups/building_retirement/<日時>/`、記録は同じ `building_id_renames.json`（`"kind": "retire"`）。経緯は [issue](../issues/archive/building_delete_leaves_contents.md)。

### 入退室の管理

エンティティ（ユーザー・ペルソナ・訪問者）の移動は **OccupancyManager**（`saiverse/occupancy_manager.py`）が一元管理し、`BuildingOccupancyLog` に記録する。ペルソナの移動は `OccupancyManager.move_entity(entity_id, entity_type, from_id, to_id)` を使う（PersonaCore のメソッドを直接呼ばない）。

W7 柱5（2026-07-21）以降の不変条件:

- **active 行の一意性**: `BuildingOccupancyLog` は AIID ごとに `EXIT_TIMESTAMP IS NULL` の行が高々 1 行（部分一意 index `uq_occupancy_active_ai`、起動時に `database/occupancy_repair.py` が重複修復 → index 作成）。
- **移動は CAS**: `move_entity` は canonical な現在地（active 行 / `User.CURRENT_BUILDINGID`）が `from_id` と一致するときだけ遷移する。stale な from は無変異で失敗する。
- **属性更新は移動 service の責務**: `persona.current_building_id` / cursor 儀式（`_mark_entry` + `_save_session_metadata`）/ `state.user_current_building_id` は `move_entity` が commit 後に一元更新する。呼び出し側で位置属性を書き換えないこと。

## 実装

- DB: `Building` / `City` / `BuildingOccupancyLog` テーブル（`database/models.py`）
- 移動制御: `saiverse/occupancy_manager.py`（`OccupancyManager`）
- 建物履歴ログ: `~/.saiverse/cities/<city>/buildings/<building>/log.json`

## 関連概念

- [Persona](persona.md) — Building に住む主体
- [Session](session.md) — Building の未読を取り込む各自の短期記憶
- [Beat](beat.md) — Building に積まれる発言
- [Item](item.md) — Building に置かれる物 / Fixture / Vessel

## 参照

- 地図: [`landscape.md`](../overview/landscape.md) §2
- DB 設計: [`reference/database-schema.md`](../reference/database-schema.md)
