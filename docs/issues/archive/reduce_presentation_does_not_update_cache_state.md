# `reduce_presentation` が単発実行されたとき、`SessionAnchor` のキャッシュ状態が更新されない

**起票**: 2026-11-29 (PR #474 の `develop` 追従精査で確認)
**ステータス**: ✅ 解決済み (2026-11-29)
**優先度**: low（発生条件は圧縮対象なし・レート制限クールダウン中などの限られた経路のみ。課金や送信には影響せず、チャットオプションのキャッシュタイマー表示や TTL 判定が実態より長めに残るだけ）
**関連**: PR #474、`sea/session_lifecycle.py` の `reduce_presentation` / `_update_cache_state_after_presentation_change` / `cache_broken_stamp`、`docs/intent/cache_lifecycle_control.md` §5.2

## 現象

PR #474 で「プロンプト内容を書き換える経路は、同じ書き込みで `SessionAnchor` の `(TTL_SECONDS, UPDATED_AT)` も更新する（キャッシュ無効化または新規設定）」というルールを導入した。

一方、PR #474 の分岐後に `develop` へ追加された `SessionLifecycle.reduce_presentation`（`sea/session_lifecycle.py`）は、`DynamicStateManager.on_metabolism` による `head` の再生成と、過去の部屋の様子・処理済み操作通知の短縮／除外（`_reduce_presented_perceptions`）を行う。

通常の会話圧縮とセットで動く経路では `save_folded_ranges` が先に `cache_broken_stamp()` を書いているため問題ないが、`require_pending=True` で `reduce_presentation` だけが単発実行される以下の 5 経路で実際に短縮・`head` 再生成が行われた場合は、プロンプトの先頭内容が変わって既存キャッシュが効かなくなるにもかかわらず、`SessionAnchor` の `(TTL_SECONDS, UPDATED_AT)` がそのまま残っていた。

1. `_handle_perception_over_budget`（知覚データのみで上限超過したときの事前チェック）
2. `maybe_run_metabolism` のレート制限（HTTP 429）クールダウン中
3. `maybe_run_emergency_precompaction` のレート制限（HTTP 429）クールダウン中
4. `_run_metabolism_locked` の圧縮対象なし（`plan.is_empty`）分岐
5. `_run_metabolism_locked` の圧縮スキップ分岐

## 修正時の注意点（なぜ PR #474 に混ぜなかったか）

上記の 3・4・5 および緊急圧縮経由の 1 は、**返答直前に走る Pulse 内の処理**で、直前に履歴の復元（`maybe_run_window_refill`）が実行されている可能性がある。

ここで無条件に `cache_broken_stamp()`（`UPDATED_AT` を過去時刻にして期限切れ扱いにする）を書き込むと、直後のコンテキスト構築で `resolve_metabolism_anchor` が「キャッシュ期限切れ」と判定し、アンカーの自動前進（§14-2）によって復元したばかりの会話範囲を同じ Pulse の中で圧縮し直してしまうリスクがある（`_refold_raw_view_folds` に `preserve_active_window=True` が必要なのと同じ構造）。

## 解決内容 (2026-11-29)

- `SessionLifecycle._update_cache_state_after_presentation_change` を追加し、条件付き UPDATE（CAS）で `(TTL_SECONDS, UPDATED_AT)` のみを更新するよう実装した（`ANCHOR_MESSAGE_ID` / `FOLDED_RANGES_JSON` および並走するアンカー更新には触れない）。
- `SessionLifecycle.reduce_presentation` に `before_reply` と `update_cache_state`（既定は `require_pending` と同値）を追加し、**実際に `head` 再生成または知覚データの短縮・通知除外が発生した回に限り** `SessionAnchor` のキャッシュ状態を更新するようにした。何も変わらなかった回（短縮対象なし / `head` 未再生成かつ部屋短縮 0 件 / DB 書き込み失敗）は既存のキャッシュ状態を一切触らない。
- 返答外（`before_reply=False`: 返答後・手動整理・定期監視ワーカー）は `cache_broken_stamp()` で失効扱いにし、返答直前（`before_reply=True`: `maybe_run_emergency_precompaction` の 429 クールダウン・`_handle_perception_over_budget`・`_run_metabolism_locked`）は有効期限内の行なら `cache_fresh_stamp()` で現行設定の TTL と現在時刻へ更新し、既に期限切れの行は失効扱いのまま維持する。
- `tests/test_cache_expiry_declaration.py` に単体・結合テスト（返答外・返答直前・復元窓の自動前進抑止・no-op 非更新・`require_pending=False` 非上書き・CAS 保護・NULL TTL 保護）を追加した。
