# LLM の失敗の種類の見分け方が、モデルの会社ごとに別々に書かれていて、少しずつ違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の L3)

## 何が食い違っているか

LLM の呼び出しが失敗したとき、各クライアントは失敗を種類に分ける。種類は `llm_clients/exceptions.py` に決まっていて (`RateLimitError` = 回数の上限、`PaymentError` = 支払い、`AuthenticationError` = 鍵の誤り、`ServerError` = 接続先の故障、`LLMTimeoutError` = 時間切れ、`SafetyFilterError` = 内容の規制、`ModelNotFoundError` = モデルが無い、など)、それぞれ `error_code` を持つ。この種類で、再試行するかどうかと、画面に出す知らせが決まる。

見分ける処理は、クライアントごとに書かれている。

1. `llm_clients/openai_errors.py` (OpenAI 互換。`llm_clients/openai.py` はこれを呼ぶだけの関数を持つ)。
2. `llm_clients/anthropic_retry_policy.py` (Anthropic)。1 とほぼ同じ文で、例外の型の名前だけが `openai.` から `anthropic.` に変わっている。
3. `llm_clients/gemini.py` の `GeminiClient._convert_to_llm_error` と、その手前の `_is_*_error` の関数群。
4. `llm_clients/xai.py` の `_convert_to_llm_error` と `_should_retry`。gRPC (xAI の通信の方式) の状態の番号を先に見る。
5. `llm_clients/ollama.py` の `_should_retry` と三つの `_is_*_error`。再試行するかだけを決め、失敗を種類に分ける処理 (`_convert_to_llm_error`) が無い。

同じ失敗に対する違いのうち、コードで確かめたもの:

- **内容の規制。** OpenAI 互換は `SafetyFilterError` に分ける。Anthropic は `_is_content_policy_error` を、分ける処理の外 (`anthropic.py` の二か所) で先に見る。Gemini と Ollama の分ける処理には規制の判定が無い。xAI は gRPC の `PERMISSION_DENIED` の詳細に規制の語があるときだけ分ける。
- **モデルが無い (404)。** `ModelNotFoundError` に分けるのは Gemini だけである。ほかは一般の `LLMError` になる。
- **429 の本文に "billing" が入る場合。** Gemini は、状態の番号が 429 なら支払いの失敗とみなさない (Gemini の 429 の本文に "billing" が入るため、と説明書きにある)。OpenAI 互換と Anthropic にはこの区別が無く、本文に "billing" があれば `PaymentError` になり、再試行しない。
- **回数の上限の判定。** どのクライアントも、例外の文に "rate" が含まれるかで判定する部分がある (Gemini、OpenAI 互換、Anthropic、Ollama、xAI)。"rate" は "generate" や "moderate" などの語の一部にもなるので、関係の無い失敗が回数の上限として扱われ、再試行される可能性がある。
- **再試行しない種類。** OpenAI 互換と Anthropic は、支払いと鍵の失敗を再試行しない。Ollama の `_should_retry` にはこの除外が無い。
- **Ollama の失敗は種類に分けられない。** Ollama のクライアントは失敗を `RuntimeError` (一般の例外) で投げる。空の応答だけは `EmptyResponseError` で投げる。

## 利用者やペルソナから見て、何が起きるか

同じ種類の失敗でも、使っているモデルの会社によって、画面に出る知らせと、再試行されるかが変わる。例:

- 指定したモデルの名前が間違っているとき、Gemini では「指定されたモデルが見つかりません」と出る。OpenAI 互換や Anthropic では一般の LLM の失敗として出る。
- Ollama で接続先の問題が起きたとき、失敗は LLM の失敗の種類にならない。会話の受け付け (`manager/runtime.py` の `handle_user_input_stream`) は、ペルソナごとに `LLMError` を受け止めてほかのペルソナへ進むので、Ollama の一般の例外はこの受け止めを通らず、同じ部屋のほかのペルソナの応答まで止まる可能性がある (途中に別の受け止めがあるかは確かめていない)。

どれも失敗が起きたときだけの違いで、普段の会話には影響しない。

## 揃え方の選択肢

1. **見分ける処理を一つの共通の関数にまとめ、会社ごとの違いは「例外の型と状態の番号の読み方」だけにする。** 共通の関数は、状態の番号 (429、402、401/403、404、5xx) を先に見て、文の中の語は番号が取れないときだけ見る。選ぶと、同じ失敗はどのモデルでも同じ知らせになる。Gemini だけにある 429 と "billing" の区別や、404 の扱いが全員に広がる。
2. **OpenAI 互換と Anthropic の複製だけをまとめ、Gemini・xAI・Ollama はそのまま置く。** 選ぶと、ほぼ同じ文の二重管理は消えるが、会社ごとの違いは残る。
3. **Ollama にだけ、失敗を種類に分ける処理を足す。** 選ぶと、Ollama の失敗もほかと同じ知らせ方と受け止めに乗る。ほかの違いは残る。

書き手の推奨は 1 である。違いの多くは「片方だけが直された」形 (Gemini の 429 の区別、Gemini の 404、OpenAI 互換の規制の判定) をしていて、どの会社にも当てはまる直し方だからである。1 が大きすぎると判断する場合でも、3 (Ollama の失敗が LLM の失敗として扱われない問題) は単独で直す価値がある。

## 確かめたこと・確かめていないこと

確かめたこと:

- 五つのクライアントの見分ける処理の中身 (上の違い)。
- `anthropic_retry_policy.py` の `_is_content_policy_error` は、`anthropic.py` の二か所で使われていること。
- Ollama のクライアントに `_convert_to_llm_error` が無く、失敗を `RuntimeError` で投げること。

確かめていないこと:

- 2026-09-26 の監査 (§3B) で同じことが挙がったと監査の行にあるが、その文書は読んでいない。
- Ollama の `RuntimeError` が、SEA の実行の途中で LLM の失敗の種類に包み直されるかどうか。包み直されなければ、上の「ほかのペルソナの応答まで止まる」が起きる。
- "rate" を含む関係の無い失敗が、実際に再試行されたことがあるか。
