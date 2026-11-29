# ペルソナ ID からパスを組む箇所が散在し、境界の保証が使用側に無い

**ステータス: 未着手** (2026-08-09 起票。Wave 0 の Building ID 工事のレビュー第 7 巡で浮上)

## 症状

`persona_id` は `~/.saiverse/personas/<id>/` のフォルダ名としてそのまま使われる。
この連結は**少なくとも 10 箇所**に散っている:

- `saiverse/data_paths.py` (`get_persona_memory_db`)
- `saiverse/day_report.py` (3 箇所)
- `saiverse/uri_resolver.py`
- `sai_memory/backup.py` (2 箇所)
- `saiverse_memory/adapter.py`
- `persona/core.py` (2 箇所 — `log.json` / `conscious_log.json`)

どこにも「組み立てた結果が親ディレクトリの内側か」の検査が無い。区切り文字や
`..` を含む ID は SAIVERSE_HOME の外へ出る。

## なぜ作成時の検査では足りないか

2026-08-09 に `_create_persona` と `spawn_entity_from_blueprint` (Blueprint の削除で 2026-11-29 に無くなった) へ
`is_safe_path_component` を入れた (2026-08-16 にさらに強い文字種契約
`is_valid_identifier` へ載せ替え — building_id_no_charset_constraint 論点 3)。
**これは新しく作る ID を狭めただけで、境界を保証していない。** 通らない経路が残る:

- 既に DB にある ID (この検査より前に作られたもの)
- import / エクスポート復元 / DB の直接編集で入った値
- 上記 10 箇所は ID の出所を問わずパスを組む

**歯止めは「値が生まれる場所」ではなく「値が効く場所」に要る。** 作成の口だけを
塞ぐと、塞いだ側が「守られている」と誤解する分だけ危うい (この issue はその誤解を
記録するために起票した)。

## 直すときの論点

1. **中央の安全なパス結合**: `safe_child_path(parent, component)` を一つ作り、
   `resolve()` した結果が `parent` の内側であることを検査して返す。上記 10 箇所を
   これに寄せる。ID を検査するのではなく**結果のパスを検査する**のが要点
   (ID の文字種契約とは独立に成り立つ)。
2. **既存データの扱い**: 起動時に危険な ID を検出して隔離するか、警告して止めるか、
   放置か。Building ID の裁定 (既存は放置) と揃えるかは別途判断が要る。
3. **同族の点検**: City 名・Building ID もパスへ入る
   (`~/.saiverse/cities/<city>/buildings/<id>/log.json`)。City 名は ASCII 検証済み、
   Building ID は 2026-08-09 に作成の口を塞いだが、**どちらも使用側の検査は無い**。
4. **脅威の格**: 単一ユーザーのローカルアプリなので、悪意ある攻撃者より「事故で
   区切り文字が入った ID」「移行スクリプトが作った値」の方が現実的。優先度は
   その前提で決める。

## 関連

- `docs/issues/building_id_no_charset_constraint.md` — 作成の口を塞いだ工事 (論点 3 が AIID)
- `docs/issues/entity_creation_has_no_transactional_boundary.md` — 同じ工事から出たもう一つの構造課題

## 経緯

- 2026-11-29: 「直すときの論点」1 の `safe_child_path(parent, relative)` を `saiverse/file_policy.py` に足した。いま使っているのは、media の URI の解決 (`saiverse/media_utils.py` の `resolve_media_uri` と `resolve_api_media_image_url`) だけである。この issue が挙げている persona_id の 10 箇所は、未着手のままである。同じ日に見つけて、直していない箇所が一つある。`saiverse/media_utils.py` の `iter_image_media` と `_iter_typed_media` では、URI を解決できなかったときに、metadata の `path` の値が、検査されないままファイルのパスとして使われる。
- 2026-11-29 (同じ日のレビューの後): アバターの値を解決する処理 (`manager/user_state.py` の `_resolve_avatar_to_path` と `api/routes/user.py`) にも、`/api/media/images/<名前>` と `/api/static/user_icons/<名前>` をフォルダにそのまま繋ぐ箇所があったので、同じ検査を通す形にした。レビューで挙がって、直さなかった点が二つある。一つは、検査してからファイルを開くまでの間に、フォルダの中のリンクが差し替えられると、別のファイルが開かれうること。これを起こすには、media のフォルダの中にリンクを作って差し替えられる必要があり、それができるのは、もともとファイルを直接読める利用者本人だけなので、直していない。もう一つは、`manager.saiverse_home` と環境変数 `SAIVERSE_HOME` が違う値のとき、`builtin_data/tools/get_visual_context.py` の `_resolve_image_path` の URI の分岐が、環境変数の側のフォルダを返すこと。本番では `manager/initialization.py` が `manager.saiverse_home` に `get_saiverse_home()` の値を入れるので、二つは同じ値になる。`_resolve_avatar_to_path` の最後の分岐 (URL でない値を、ファイルのパスとして返す) にも、同じ検査を足した。DB に保存されたパスから画像・音声・動画を探す処理 (`saiverse/media_utils.py` の `_resolve_item_image`、`_resolve_item_typed_file`、`_resolve_persona_image`、`_resolve_building_image`) は、許されたフォルダの外を指す値を飛ばして、`saiverse_home` の下の候補を続けて探す形にした。
- 2026-11-29 (リリースの経路): この修正は、まはーの判断で、develop 向けの PR を経由せず、リリース用のブランチ `release/v0.3.37` に直接載せた (利用者に届くまでの時間を短くするため)。それまでは、ブランチ `fix/media-uri-boundary` に置いて、PR にするかどうかのまはーの判断を待っていた。push は、まはーの実機確認の後にする。範囲の記録は `docs/overview/release_history.md` の 2026-11-29 の行にある。
- 2026-11-29 (実機確認): まはーの本番で、スペル「URI閲覧」が `documents` フォルダの中のファイルを今までどおり読め、フォルダの外を指す指定は開けないことを確かめた。画像の表示も今までどおりだった。実機確認の前は、台帳の行は「まはーが実機で起動と、画像とアバターの表示を確かめる」を次の一手にしていた。
- 2026-11-29 (発行): media の URI の修正は v0.3.37 として発行した (発行の記録は `docs/overview/release_history.md`)。台帳の行は外した。直前の行の文面は「フォルダの外を指す値を解決しないようにする修正は、リリース用のブランチ release/v0.3.37 にあり、main 向けの PR に載っている。次 = まはーが PR を確認してマージする。」だった。この issue が挙げている persona_id の 10 箇所は未着手のままなので、ステータスは変えていない。
