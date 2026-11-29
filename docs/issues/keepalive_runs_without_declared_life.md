# ライフを設定していないペルソナで、キャッシュを延ばす呼び出し (keep-alive) が止まらない

**ステータス: 検証待ち** (2026-11-29 起票・修正。全体監査で見つかった。[構造監査レポート](../overview/architecture_health.md) §3.10)

## 症状

次の三つが揃ったペルソナでは、一度会話したあと、SAIVerse を動かしている間、keep-alive (キャッシュが切れる前に送る、意味の無い極小の LLM 呼び出し) が止まらずに続いていた。

1. 自律行動が ON (`AI.AUTONOMY_ENABLED`。新しく作ったペルソナは ON で作られる)。
2. explicit キャッシュのモデル (Anthropic) を使っている。
3. ライフを設定していない。

呼び出しの間隔は、キャッシュの期限の 7 割 (`cache_threshold_ratio` の既定 0.3) で、5 分のキャッシュなら 3 分半ごと、1 時間のキャッシュなら 42 分ごと。1 回ごとに、提示コンテキスト全体をキャッシュ読みの価格で読む料金がかかる。

v0.3 では自律の駆動を出荷していない (`saiverse/autonomy_wiring.py` の `AUTONOMOUS_DRIVING_SHIPPED = False`) が、keep-alive はこの定数で止まる対象に入っていなかった。

## 原因

`saiverse/day_plan.py` の `is_keepalive_allowed` は、その日のライフが宣言されていないとき True (「旧挙動のまま — 完全後方互換」) を返していた。[life.md](../intent/life.md) §10 の不変条件 2 は「設定なき有効期限延長なし：keep-alive・TTL extend はユーザーが設定したライフの中でのみ作動する」で、コードが設計と食い違っていた。

新しいペルソナを自律 ON で作る理由として、`manager/persona.py` の説明書きは「ライフが未設定なら自律 ON でも発火しない」と書いている。keep-alive は、この前提から漏れていた。

## 直したこと (2026-11-29)

- `is_keepalive_allowed` は、lives が宣言されていない日 / ペルソナで False を返す。現在時刻が、宣言されたライフ区間の中にあるときだけ True。
- lives を読めなかったとき (`resolve_business_day` が None) と、判定の途中の例外は、今までどおり True (宣言済みのライフの最中に、読み取りの失敗でキャッシュ維持を止めないため)。
- `run_cache_keepalive` (`sea/runtime.py`) は `is_keepalive_allowed` が False のとき LLM を呼ばず、anchor も touch しないので、次の予約も入らない (もとからの作り)。

テスト: `tests/test_life_phase3.py` の `test_keepalive_not_allowed_when_no_lives_declared` と `test_keepalive_without_lives_declared_does_not_call_the_llm`。

## 利用者から見た変化

- v0.3 の利用者: keep-alive は起きなくなる (v0.3 ではライフが宣言されないため)。会話のキャッシュは、最後の会話から期限 (5 分または 1 時間) が過ぎると切れる。次の会話の最初の 1 回は、キャッシュを書き直す料金になる。
- ライフを設定したペルソナ (v0.4 以降): ライフの時間帯の中だけ keep-alive が動く (今までと同じ)。

## まだ確かめていないこと

- 実際の利用者の環境で、この呼び出しがどれだけ起きていたか。まはーの本番には当てはまるペルソナがいない (20 人中 19 人が自律 OFF、ON の 1 人は Anthropic のモデルを個別に設定していない) ので、ログでは確かめられなかった。
- lives を読めない状態が続く環境では、今までどおり keep-alive が続く。

## 関連

- [life.md](../intent/life.md) §5.2、§10 不変条件 2
- [cache_lifecycle_control.md](../intent/cache_lifecycle_control.md) §8.5

## 経緯

- 2026-11-29: 修正は PR #539 で develop に入った (テスト全件 11,358 件通過、Codex の自動レビューは指摘なし)。v0.3.38 のリリース用のブランチに載せた。それまでの台帳の行は「修正は、ブランチ fix/keepalive-requires-life にあり、develop 向けの PR に載っている。次 = まはーが PR を確認してマージし、いつ出すかを決める。」だった。
- 2026-11-29 (発行): v0.3.38 として発行した (発行の記録は `docs/overview/release_history.md`)。それまでの台帳の行は「develop に入り、リリース用のブランチ release/v0.3.38 に載っている。次 = まはーが main 向けの PR を確認してマージする。」だった。
