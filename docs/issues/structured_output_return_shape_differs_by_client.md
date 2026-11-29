# 構造化出力の答えが壊れていたときの扱いが、モデルの会社ごとに違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の L2)

## 何が食い違っているか

Playbook の LLM ノードに `response_schema` (答えの形) を付けると、各 LLM クライアントの `generate` は答えを決まった形の JSON で返させる。`llm_clients/base.py` の `generate` の型は `str | Dict[str, Any]` で、辞書で返すか文字列で返すかはクライアントに任されている。答えが読めなかったときにどうするかも、クライアントごとに違う。

| クライアント | 答えが読めたとき | JSON として読めないとき | 必要なキーが欠けているとき |
|---|---|---|---|
| OpenAI 互換 (`llm_clients/openai.py` の `generate` 内の構造化出力の分岐) | 辞書 | `InvalidRequestError` (LLM の失敗の一種) を投げる | `InvalidRequestError` を投げる (`_validate_required_schema_keys` で確かめる) |
| Gemini、ストリームを使わない経路 (`llm_clients/gemini.py`) | 辞書 | `InvalidRequestError`。JSON でも辞書でなければ同じく投げる。空なら再試行 | 確かめない |
| Gemini、ストリームで受ける経路 (同じファイル) | 辞書 | `InvalidRequestError`。ただし JSON が辞書でない (一覧など) と、投げずに文字列のまま返す | 確かめない |
| Anthropic (`llm_clients/anthropic.py` の `parse_structured_response`) | 辞書 | 警告をログに出し、**生の文字列を返す** | 確かめない |
| Codex (`llm_clients/openai_codex.py`) | 辞書 | `RuntimeError` (LLM の失敗の種類ではない一般の例外) を投げる | 確かめない |
| xAI (`llm_clients/xai.py` の `_generate_with_schema`) | 辞書 (答えの形から作ったモデルで読む) | 読む部品 (xai_sdk と pydantic) が投げる例外のまま | 読む部品の検査に任せる |
| Ollama (`llm_clients/ollama.py`) | **JSON の文字列** (読まずに返す) | 文字列のまま返す。最後の予備の経路では空の文字列も返す | 確かめない |
| NVIDIA NIM (`llm_clients/nvidia_nim.py`) | **JSON の文字列** (ツール呼び出しの引数)。履歴の抜粋 (`history_snippets`) があると、その前に付けて返す | 文字列のまま返す | 確かめない |

受け取る側の `sea/runtime_state.py` の `process_structured_output` は、辞書ならそのまま、文字列なら `extract_structured_json` で JSON を探して読む。読めなければ警告をログに出して `False` を返し、答えを Playbook の変数 (`output_key`) に入れないまま先へ進む。

## 利用者やペルソナから見て、何が起きるか

同じ Playbook でも、モデルを替えると、答えが壊れたときの結果が変わる。

- OpenAI 互換と Gemini では、壊れた答えは LLM の失敗になり、その回の処理が止まる。会話の中なら、失敗の知らせ (「LLMからの応答を解析できませんでした」など) が出る。
- Anthropic、Ollama、NIM では、壊れた答えは失敗にならない。ログに警告が出るだけで、Playbook は答えの変数が空のまま次のノードへ進む。次のノードが答えのキー (`decision.action` など) を読むと空の値を受け取る。判断の Playbook なら、決まっていない判断で `judgment_finalize` が走る可能性がある。利用者の画面には何も出ない。
- Codex では失敗にはなるが、LLM の失敗の種類ではないので、会話の画面では「予期せぬエラー」として扱われる可能性がある (受け止める側の扱いは確かめていない)。
- 必要なキーが欠けた答えを失敗にするのは OpenAI 互換だけである。ほかは欠けたまま通す。

答えが壊れるのは稀で、日常の会話で目にすることは少ないと考えられる。ローカルの小さなモデル (Ollama や OpenAI 互換の llama.cpp) では起きやすくなる。

## 揃え方の選択肢

1. **全部のクライアントを「辞書を返す。読めなければ `InvalidRequestError`」に揃える (OpenAI 互換と Gemini の動きに揃える)。** 必要なキーの検査を入れるかは別に決める。選ぶと、どのモデルでも、壊れた答えは失敗として知らせが出る。いま Anthropic・Ollama・NIM で黙って進んでいる回が、失敗として止まるようになる。
2. **クライアントは今のままにして、受け取る側 (`process_structured_output`) で、読めなかったら失敗として扱う。** 選ぶと、利用者から見た結果は 1 とほぼ同じになる。クライアントごとの返し方の違いは残る。
3. **全部のクライアントを「読めなくても先へ進む」に揃える (Anthropic・Ollama・NIM の動きに揃える)。** 選ぶと、OpenAI 互換と Gemini で出ていた失敗の知らせが消え、黙って空の答えで進むようになる。

書き手の推奨は 1 である。返す形の約束をクライアントの境目で一つにすれば、受け取る側はモデルを気にしなくてよくなる。壊れた答えを黙って空の判断として進めるのは、ペルソナが自分で決めていない判断を実行することになりうるので、3 は勧めない。必要なキーの検査を全員に入れるかは、ローカルのモデルでの失敗の増え方を見て決める余地がある。

## 確かめたこと・確かめていないこと

確かめたこと:

- 表の各クライアントの、答えを返す部分のコード。
- `process_structured_output` と `extract_structured_json` の動き (辞書でなければ読み、読めなければ変数に入れずに `False`)。

確かめていないこと:

- 答えの変数が空のまま進んだとき、判断の Playbook (`judgment_finalize` を使うもの) が実際にどう振る舞うか。
- Codex の `RuntimeError` と xAI の読み取りの例外が、会話の画面でどう表示されるか。
- 表の中の Gemini の二つの経路が、それぞれどの呼ばれ方で通るか (同じ `generate` の中のストリームを使う分岐と使わない分岐として読んだ)。
