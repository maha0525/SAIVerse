# 構造化出力の答えの形を整える処理が二つあり、OpenAI と NIM のほうは古いまま

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の L1)

## 何が食い違っているか

OpenAI の構造化出力 (答えを決まった形の JSON で返させる機能) の厳密なモードは、送る答えの形 (JSON Schema) に条件を付けている。型の名前は `integer` / `number` / `boolean` で書く、オブジェクトには `additionalProperties: false` を付ける、`required` にすべてのキーを並べる、の三つである。SAIVerse の Playbook やツールの答えの形はもっとゆるく書かれている (`"type": "int"` など) ので、送る前に整える。この整える処理が二つある。

1. `llm_clients/openai.py` の `OpenAIClient._add_additional_properties`。OpenAI 互換のクライアント (OpenAI 本家、LM Studio や llama.cpp などの OpenAI 互換の接続先) と、それを受け継ぐ NVIDIA NIM のクライアント (`llm_clients/nvidia_nim.py`。答えの形をツールの定義として送る) で使われる。
2. `llm_clients/schema_utils.py` の `normalize_schema_for_strict_json_output`。Codex のクライアント (`llm_clients/openai_codex.py`) だけで使われる。ファイルの説明書きには「元は `OpenAIClient._add_additional_properties` にあった。こちらが正」と書かれているが、1 は置き換えられずに残っている。

同じ答えの形を渡したときの違いは三つある。

- **`required` の並び。** 1 は `list(set(existing_required + all_keys))` で、集合を経由するので並び順が決まらない。Python は起動のたびに文字列の並べ方の基準を変えるので、SAIVerse を起動し直すと並びが変わりうる。2 は、もとの `required` の順、そのあと `properties` の順で、重複だけを取り除く。
- **型を一覧で書いたもの** (`"type": ["object", "null"]`)。2 は一覧の中の型の名前も整え、`object` を含めばオブジェクトとして扱う。1 は文字列の型しか見ない。
- **`required: null` と書かれたもの。** 2 は空の一覧として扱う。1 は `None` に一覧を足そうとして例外になる。

## 利用者やペルソナから見て、何が起きるか

いま見える影響は、ほとんど無い。

- 型を一覧で書いた答えの形と、`required: null` は、`builtin_data/` の中には見つからなかった。利用者が自分で書いた Playbook で使えば、OpenAI と NIM でだけ失敗しうる。
- `required` の並びが変わるのは、SAIVerse を起動し直したときだけで、一回の起動の間は変わらない。NIM では答えの形がツールの定義として送られるので、起動し直すと送る中身の先頭部分が前回と変わり、接続先のキャッシュが効かない回が一度起きる可能性がある。OpenAI 本家や llama.cpp で並びの違いが答えの中身に影響するかは確かめていない。

## 揃え方の選択肢

1. **OpenAI と NIM も `normalize_schema_for_strict_json_output` を使う (正とされている側に揃える)。** `_add_additional_properties` を消すか、中身を 2 を呼ぶだけにする。選ぶと、`required` の並びが起動のたびに変わらなくなり、型の一覧と `required: null` も Codex と同じに扱われる。利用者から見える変化は、上の稀な場合に失敗しなくなることだけである。
2. **今のまま置く。** 見える害はほぼ無いが、片方だけ直される食い違いが今後も起きうる。

書き手の推奨は 1 である。2 の説明書きが既に「こちらが正」と書いており、置き換えが途中で止まっているだけに見えるからである。

## 確かめたこと・確かめていないこと

確かめたこと:

- 二つの処理の中身と、それぞれを使う場所 (`openai.py` の二か所から `openai_runtime.py` の要求の組み立てへ渡す、`nvidia_nim.py` の一か所、`openai_codex.py` の三か所)。
- `builtin_data/` の中に、型を一覧で書いてオブジェクトを含むものと、`required: null` が無いこと。

確かめていないこと:

- `required` の並びの違いが、OpenAI 本家や llama.cpp の答えの中身やキャッシュに影響するか。
- 環境変数 `PYTHONHASHSEED` で並べ方の基準を固定している環境があるか。
