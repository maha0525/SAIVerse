# LLM の使用量を記録する処理が 5 か所に書き写され、失敗時の扱いと記録の中身が場所ごとに違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の M8)

関連: [llm_usage_accounting_gaps.md](llm_usage_accounting_gaps.md) (失敗で終わった呼び出しの使用量が記録されない経路の設計課題。この issue はその一部と重なる)

## 何が食い違っているか

LLM を 1 回呼んだら、その使用量 (トークン数と料金) を `llm_usage_log` 表に 1 行記録する。記録の手順は次のとおりである。

1. LLM のクライアントから `consume_usage()` (直前の呼び出しの使用量を一度だけ取り出す関数) で使用量を取り出す。
2. `UsageTracker.record_usage` (`saiverse/usage_tracker.py`、使用量を表に書く関数) に、モデル・トークン数・時刻・どのペルソナの分か・用途の分類を渡す。

この手順をまとめた共通の関数として、`UsageTracker.record_client_usage` (`saiverse/usage_tracker.py`) がある。クライアントを渡すと 1 と 2 を行い、途中の例外は警告のログにして受け止める。これを使っているのは `sai_memory/memory/entity_extractor.py`、`sai_memory/curation_ops.py`、`saiverse/media_summary.py`、`saiverse/day_plan.py` である。

共通の関数を使わず、同じ手順を自分で書いている場所が 5 つある。

| 場所 | 何の呼び出しか | 例外を受け止めるか | 記録のほかにすること |
|---|---|---|---|
| `sea/runtime_llm.py` の `_record_llm_usage` | 会話の返事など、Playbook の LLM ノード | 受け止めない | キャッシュの保管料の記録、Pulse の合計への加算、`touch_anchor_after_llm_call` |
| `sea/runtime_llm.py` のスペルの続きの生成 (同じファイルの中ほど、`node_type="llm_spell_retry"`) | スペルを唱えた後の続きの返事 | 受け止めない | 上と同じ 3 つを、上の関数を使わずに書いている |
| `sea/work_session.py` の `_record_llm_usage` | 作業セッションと `tell` スペル | 記録は受け止めない。`touch_anchor_after_llm_call` だけ受け止める | 上と同じ 3 つ |
| `sai_memory/arasuji/generator.py` の `_record_llm_usage` | Chronicle のあらすじの生成 | 受け止める | 無し |
| `sai_memory/memopedia/generator.py` の `_record_llm_usage` | Memopedia のページの生成 | 受け止める | 無し |

`touch_anchor_after_llm_call` (`sea/session_lifecycle.py`) は、LLM の呼び出しが成功した後に、キャッシュの有効期限の記録 (anchor) を「今使った」に更新し、keep-alive などの予約を入れる関数である。

### 違い 1: 失敗した呼び出しの使用量を記録するか

- `entity_extractor.py` と `curation_ops.py` は `record_client_usage` を `finally` の中で呼ぶ。LLM の呼び出しが例外で終わっても、クライアントが使用量を持っていれば記録する。
- `arasuji/generator.py` は、空の応答 (`EmptyResponseError`) のときも記録する。それ以外の例外では記録しない。
- `memopedia/generator.py` と `work_session.py` は、`generate` が正常に戻ったときだけ記録する。
- `runtime_llm.py` の扱いは [llm_usage_accounting_gaps.md](llm_usage_accounting_gaps.md) に詳しく書かれている。

### 違い 2: anchor の更新が失敗したとき

- `work_session.py` は `touch_anchor_after_llm_call` を `try` で囲み、失敗を DEBUG のログにして先へ進む。
- `runtime_llm.py` の二つの場所は囲んでいない。`touch_anchor_after_llm_call` の中で anchor の書き込み (`update_anchor_for_model`) が例外を出すと、その例外は LLM ノードの処理へそのまま出る。LLM の呼び出しは成功し、使用量も記録された後である。

### 違い 3: どのペルソナの使用量かが渡されていない場所

`sai_memory/curation_ops.py` の `plan_split` (Memopedia のページを分ける計画を LLM に作らせる関数) は、`record_client_usage` に `persona_id` を渡していない。`plan_split` は引数に `persona_id` を持たない。呼び出し元の `run_pending_plans` は `persona_id` を持っている。

```python
get_usage_tracker().record_client_usage(
    llm_client,
    node_type="curation_ops",
    category="memory_weave_generate",
)
```

## 利用者やペルソナから見て、何が起きるか

- **使用量の画面でペルソナを選んだとき**: 使用量の画面 (`frontend/src/app/usage/page.tsx`) はペルソナで絞り込める。`plan_split` の使用量はペルソナが空の行として記録されるので、ペルソナで絞り込むと含まれない。そのペルソナの Memopedia のページ分けにかかった料金が、そのペルソナの合計に出ない。全体の合計には含まれる。これは今も起きている表示の違いである。
- **失敗した呼び出し**: 同じ「LLM の呼び出しが例外で終わった」場面でも、知識の抽出では料金が記録され、Memopedia のページの生成や作業セッションでは記録されない。プロバイダが失敗した呼び出しにも料金を取る場合、画面の合計が実際の請求より少なくなる。どの失敗に料金がかかるかは、プロバイダと失敗の種類による。
- **anchor の更新の失敗**: 会話の返事やスペルの続きの生成で、anchor の書き込みが失敗すると、LLM は返事を作り終えて料金も記録されたのに、その返事の処理がエラーで終わる可能性がある。作業セッションでは同じ失敗が無視されて返事が続く。anchor の書き込みが例外を出す場面 (データベースのロックなど) は少ないと考えられ、起きた記録は確かめていない。

## 揃え方の選択肢

1. **5 つの場所を `record_client_usage` に寄せる。** 共通の関数に「キャッシュの保管料の記録」を足すかどうかを決める (今は会話の経路だけが行っている)。Pulse の合計への加算と anchor の更新は会話の経路に固有なので、`runtime_llm.py` の `_record_llm_usage` に残し、スペルの続きと作業セッションもその関数を使う形にする。利用者から見ると、記録の中身 (ペルソナ・時刻・分類) の書き漏れが場所ごとに起きにくくなる。
2. **失敗した呼び出しの記録を、どちらかに揃える。** 「例外で終わっても、クライアントが使用量を持っていれば記録する」(`finally` の形) に揃えると、画面の合計が実際の請求に近づく。「成功したときだけ記録する」に揃えると、今記録されている失敗の分が画面から消える。前者は [llm_usage_accounting_gaps.md](llm_usage_accounting_gaps.md) の方向と同じである。
3. **anchor の更新の失敗を、どちらかに揃える。** 作業セッションの形 (ログにして先へ進む) に揃えると、返事が anchor の書き込みの失敗で止まらなくなる。その代わり、anchor が古いまま残り、次の会話でキャッシュが切れていると判断される可能性がある (料金はキャッシュの書き直しの分だけ増える)。会話の経路の形 (例外を出す) に揃えると、作業セッションも同じ失敗で止まる。
4. **`plan_split` に `persona_id` を渡す。** 呼び出し元の `run_pending_plans` が持っている `persona_id` を引数で渡す。利用者から見ると、ペルソナで絞り込んだ使用量にページ分けの料金が入る。ほかの選択肢と独立に行える。

書き手の推奨は、選択肢 4 をすぐ行い、選択肢 1 で書き写しを減らしたうえで、選択肢 2 は「`finally` の形」、選択肢 3 は「作業セッションの形 (ログにして先へ進む)」に揃えることである。理由: 選択肢 4 は表示が今ずれている。選択肢 3 は、使用量と anchor の記録は返事の成否に付随する記録であり、記録の失敗で返事そのものを失うのは損が大きい。ただし選択肢 3 で anchor の失敗を受け止めるときは、DEBUG ではなく WARNING 以上で残す方がよい (今の作業セッションの DEBUG では気づけない)。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- `record_client_usage` の中身と、それを使っている 4 つのファイル。
- 5 つの場所の記録の書き方、例外の受け止め方、記録のほかにしていること (上の表)。
- `entity_extractor.py` と `curation_ops.py` は `finally` で記録し、`memopedia/generator.py` と `work_session.py` は `generate` が戻った後でだけ記録し、`arasuji/generator.py` は空の応答のときも記録すること。
- `work_session.py` だけが `touch_anchor_after_llm_call` を `try` で囲んでいること。
- `plan_split` が `persona_id` を受け取らず、`record_client_usage` にも渡していないこと。使用量の画面と `api/routes/usage.py` がペルソナで絞り込むこと。

確かめていないこと:

- 失敗した呼び出しのあと、クライアントが使用量を持っているかどうか (クライアントごとに違う可能性がある)。
- `update_anchor_for_model` が実際に例外を出す条件と、それが起きた記録。
- `plan_split` が実際にどれくらいの頻度で動いているか (編纂プランの実行が今どの経路で動くか)。
