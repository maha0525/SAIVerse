# Discord から届いた発言の受け付けが、画面からの発言の受け付けより古い作りのまま残っている

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の A8)

## 何が食い違っているか

「ユーザーの発言を受け取って、部屋のペルソナに応答させる」処理が、`manager/runtime.py` の中に二つある。

1. `handle_user_input_stream` — 画面のチャットから送った発言を受ける。応答を少しずつ画面へ流す。
2. `handle_user_input` — 応答をまとめて返す。リポジトリの中で呼んでいるのは、Discord との接続 (`manager/gateway.py` の `gateway_handle_human_message`) だけである (ほかはテスト)。

二つとも、発言を保存してからペルソナを起こす点 (`_persist_user_utterance`。保存と同じ処理の中で現在地を照合する) と、`pulse_dispatcher.dispatch_user_utterance` で各ペルソナを起こす点は同じである。違いは次のとおり。

| 点 | 画面用 (1) | Discord 用 (2) |
|---|---|---|
| 発言先の部屋 | 呼び出し元が部屋を指定でき、ユーザーの現在地と違えば断る | 常にユーザーの現在地。部屋を受け取らない |
| 同じ発言の二重送信 | `client_message_id` を保存に渡し、同じ ID が既にあればペルソナを起こさない | `client_message_id` を受け取らず、渡さない |
| ペルソナの一人が失敗したとき | モデルが使えない (`ModelUnavailableError`) と、LLM の失敗 (`LLMError`) の両方を受け止め、ほかのペルソナへ進む | `ModelUnavailableError` だけを受け止める。`LLMError` が出ると、残りのペルソナは起こされず、例外が呼び出し元へ抜ける |
| 何も届かなかったとき | 最後に一度だけ確かめ、「応答できる相手がいません」「返事が生まれませんでした」を出す | 確かめない |
| ペルソナを起こすときの付属情報 | `metadata` (添付など)、選んだ Playbook、引数、先に唱えるスペルを `run_sea_user` と `pulse_options` に渡す | `run_sea_user(p, building_id, message)` だけで、`metadata` を渡さない |
| 停止ボタン | 効く | 無い |

監査の行は「Discord 用には現在地の照合が無い」と書いていたが、Discord 用も保存のときの照合 (`insert_building_message_with_location_guard`) は通っている。無いのは「指定された部屋と現在地を比べる」照合で、Discord 用は部屋を受け取らないので比べる相手が無い。また「ペルソナごとにエラーを受け止める処理が無い」も正確には、`ModelUnavailableError` だけは受け止めている。

## 利用者やペルソナから見て、何が起きるか

**いまは、利用者からは何も見えない。** 理由は二つある。

1. Discord との接続は既定で動かない (`discord_gateway/integration.py` は環境変数 `SAIVERSE_GATEWAY_ENABLED` が 1 / true / yes のときだけ起動する)。
2. 動かしても、Discord の発言はここまで届かないように見える。`discord_gateway/saiverse_adapter.py` の `GatewayHost.handle_human_message` は `self.manager.gateway_handle_human_message` を引数 `message` 一つで呼ぶが、`manager/gateway.py` の `gateway_handle_human_message` は `message` と `context` の二つを必須で受け取る。このままだと呼んだ時点で引数が足りない例外になる可能性が高い (実際に動かしては確かめていない)。

接続を直して Discord から使えるようにした場合は、次のことが起きうる。

- Discord のチャンネルに結びついた部屋ではなく、画面でユーザーがいる部屋のペルソナが応答する (`gateway_handle_human_message` は `context.building_id` を `handle_user_input` に渡していない)。
- 同じ発言が二度記録される可能性がある。`handle_user_input` が保存したあと、`gateway_handle_human_message` が `_append_gateway_history` でチャンネルの部屋にもう一度書く。
- 一人目のペルソナが LLM の失敗で止まると、同じ部屋の二人目以降は応答しない。
- `handle_user_input` が返す一覧には、モデルが使えなかった知らせしか入らない。ペルソナの応答そのものは、別の経路 (`sea/runtime_emitters.py` から呼ばれる `gateway_handle_ai_replies`) で Discord へ送られる作りになっている。

## 揃え方の選択肢

1. **Discord 用を画面用の動きに揃える。** `handle_user_input` を `handle_user_input_stream` の結果をまとめて返す形にするなど、受け付けの処理を一つにする。選ぶと、Discord からの発言も、画面からの発言と同じ守り (二重送信の防止、一人の失敗で全員を止めない、何も届かなかったときの知らせ) を受ける。Discord の接続そのものの直し (引数の数、部屋の指定、二重記録) は別に要る。
2. **Discord 用の受け付けを消す。** Discord との接続をいまは使わないものとして扱い、`handle_user_input` と `gateway_handle_human_message` を外す。選ぶと、二つ目の受け付けが無くなり、食い違いそのものが消える。Discord を使いたくなったときは作り直しになる。
3. **今のまま置く。** 既定で動かず、動かしても届かないので、利用者への害は無い。食い違いは残る。

書き手の推奨は 2 である。Discord の接続は既定で止まっていて、引数の数の食い違いから見て、少なくともこの経路はしばらく誰も動かしていない可能性が高い。動かない受け付けを画面用に追従させ続けるより、使うと決めたときに画面用の受け付けの上に作り直すほうが、食い違いが再び生まれにくい。Discord を近く使う予定があるなら 1 になる。

## 確かめたこと・確かめていないこと

確かめたこと:

- 二つの関数の中身 (上の表)。
- `handle_user_input` を呼ぶのは `manager/gateway.py` の `gateway_handle_human_message` と、テスト (`tests/test_image_only_utterance_path.py`、`tests/test_user_utterance_durability.py`) だけであること。
- `GatewayHost.handle_human_message` が引数一つで呼び、受ける側が二つを必須にしていること。`_run_blocking` は受け取った引数をそのまま渡すだけであること。
- 接続の起動が `SAIVERSE_GATEWAY_ENABLED` で決まり、既定は止まっていること。

確かめていないこと:

- Discord の接続を実際に動かしたときに、引数の数の食い違いでどこまで進んで止まるか。テスト `discord_gateway/tests/test_saiverse_adapter.py` は偽の manager を使っていて、本物の `gateway_handle_human_message` とは引数の数が合っている。
- Discord を今後使う予定があるか (オーナーの判断)。
