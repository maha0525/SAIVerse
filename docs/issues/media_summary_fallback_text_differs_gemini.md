# 音声と動画を説明の文に置き換えるとき、要約が無い場合の文が Gemini とほかで違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の L6)

## 何が食い違っているか

音声や動画をそのまま受け取れないモデルには、添付の代わりに説明の文 (`[音声: URI] 要約`) を本文に足して送る。この文を作る処理が二つある。

1. `llm_clients/gemini.py` の、メッセージを Gemini の形に変える処理の中 (音声は `# === Audio processing ===`、動画は `# === Video processing ===` の節)。モデルの設定で `supports_audio` / `supports_video` が偽のときに通る。
2. `llm_clients/utils.py` の `audio_summary_note`・`video_summary_note` と、それらを並べる `inject_audio_video_summaries`。`llm_clients/base.py` の `_inject_unsupported_media_summaries` から使われ、Gemini 以外のクライアントが通る。

要約が作れなかったときと、要約を作らない印 (`__skip_audio_summary__` など。要約を作る呼び出しそのものが無限に繰り返さないための印) が付いているときの文が違う。

- 1 は `[音声: URI] (要約を取得できませんでした)` と書く。

  ```python
  summary_note = summary or "(要約を取得できませんでした)"
  note = f"[音声: {attachment['uri']}] {summary_note}"
  ```

- 2 は `[音声: URI]` だけを書く。

  ```python
  return f"[音声: {uri}]"
  ```

動画も同じ形で違う。画像についても、Gemini は「(要約を取得できませんでした)」を付け、`utils.py` の `image_summary_note` は URI だけを書く (この行の範囲の外だが、同じ形の違い)。

システム通知に付いた音声・動画は、どちらの処理も `system_notice_media_note` / `system_notice_media_notes` (保存済みの要約か URI だけを使う) に任せていて、ここは揃っている。

## 利用者やペルソナから見て、何が起きるか

要約が作れなかった音声・動画について、ペルソナが読む文が、モデルの会社によって少し違う。Gemini のペルソナは「要約を取得できませんでした」と読み、ほかのペルソナは URI だけを読む。どちらでも、ペルソナは中身を知らないまま、添付があったことだけを知る。

`builtin_data/models/` の Gemini のモデルは、`gemini-decision-1` (と `-paid`) を除いて、`supports_audio` と `supports_video` を真にしている。このため、1 の処理を通るのは、その二つのモデルか、利用者が音声・動画を受け取れないと設定した Gemini のモデルを使ったときだけである。

見える影響は小さい。

## 揃え方の選択肢

1. **Gemini も `utils.py` の関数を使う (URI だけの形に揃える)。** 選ぶと、Gemini のペルソナも、要約が無いときは URI だけを読む。
2. **`utils.py` の側にも「(要約を取得できませんでした)」を足す (Gemini の形に揃える)。** 選ぶと、どのモデルのペルソナも、要約が無かったことを文で知る。`sea/sluice.py` の `_media_note_tokens` (送る量の見積もり) の固定部分の字数を合わせて見直す必要がある。
3. **今のまま置く。**

書き手の推奨は 2 である。URI だけだと、ペルソナには「要約が無い」のか「中身を見る必要が無い」のかが区別できない。「取得できなかった」と書けば、ペルソナは中身を知らないことを正直に言える。どちらを選ぶ場合も、文を作る関数を一つにして、Gemini と他のクライアントの両方から使うのがよいと考える。

## 確かめたこと・確かめていないこと

確かめたこと:

- 二つの処理の、要約が無いときの文。
- `inject_audio_video_summaries` を使うのが `base.py` の `_inject_unsupported_media_summaries` だけであること。
- 組み込みの Gemini のモデルの `supports_audio` / `supports_video` の値。

確かめていないこと:

- `gemini-decision-1` が、音声・動画の添付があるメッセージを受け取る場面があるか。
- `sea/sluice.py` の見積もりの固定部分 (`_MEDIA_NOTE_FORMAT_CHARS`) が、どちらの文の長さに合わせてあるか。
