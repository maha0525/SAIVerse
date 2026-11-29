# ペルソナの発言に付いた音声や動画が、流れてくる最中の表示と、読み込み直した後の表示とで違う

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の F2)

## 何が食い違っているか

ペルソナの発言の記録 (`metadata`) には、添付の一覧が `images` (古い形式。中身は全部画像) と `media` (新しい形式。一件ごとに `type` で画像・音声・動画を区別する) のどちらかの名前で入る。添付の一覧から、画面に出すための URL を作る規則が、次の 3 か所に書かれている。

1. サーバー側の `api/routes/chat.py` の中の `_classify_and_append` (履歴の一件を画面に返す形に整える処理の一部)。履歴を読み込むとき (`/api/chat/history`) に使われる。
   - `images` と `media` の**両方**を読む。
   - 一件ごとに、`type` が `audio` か、`mime_type` が `audio/` で始まれば音声として `/api/media/audio/<ファイル名>` に、`video` なら動画として `/api/media/video/<ファイル名>` に、それ以外は画像として `/api/static/uploads/<ファイル名>` に振り分ける。
   - ファイルの場所は `path` から取り、`path` が無ければ `uri` の `saiverse://image/`・`saiverse://audio/`・`saiverse://video/` の三種類を読む。

   ```python
   if item_type == "audio" or item_mime.startswith("audio/"):
       audios_buf.append(ChatMessageImage(url=f"/api/media/audio/{name}", ...))
   elif item_type == "video" or item_mime.startswith("video/"):
       videos_buf.append(ChatMessageImage(url=f"/api/media/video/{name}", ...))
   else:
       images_buf.append(ChatMessageImage(url=f"/api/static/uploads/{name}", ...))
   ```

2. 画面側の `frontend/src/app/page.tsx` の、流れてくるイベント `streaming_complete` (流し込みの発言が確定した合図) の処理。
3. 同じファイルの、流れてくるイベント `say` (流し込みを使わない発言の合図) の処理。2 と 3 は同じ処理の丸写しで、コメントには「chat.py の処理を写したもの (mirrors chat.py logic)」と書かれている。
   - `images` と `media` の**どちらか一方**だけを読む (`images` があれば `media` は読まない)。
   - 種類で振り分けない。全部を画像として `/api/static/uploads/<ファイル名>` にする。
   - `uri` は `saiverse://image/` だけを読む。`saiverse://audio/` や `saiverse://video/` の `uri` しか持たない添付は、URL が作れずに捨てられる。

   ```ts
   const mediaItems = sayMeta.images || sayMeta.media || [];
   ...
   if (!imgPath && img.uri) {
       const prefix = "saiverse://image/";
       ...
   }
   if (imgPath) {
       sayImages.push({ url: `/api/static/uploads/${filename}`, mime_type: img.mime_type });
   }
   ```

## 利用者やペルソナから見て、何が起きるか

ペルソナの発言に音声や動画が付いた場合に、次のことが起きる。

- 添付が `path` を持っているとき: 流れてくる最中の吹き出しに、音声や動画のファイルが画像として置かれ、壊れた画像として表示される。
- 添付が `uri` だけを持っているとき (`saiverse/media_utils.py` の `store_audio_bytes` / `store_video_bytes` が作る形): 流れてくる最中の吹き出しには、その添付が出ない。
- 記録に `images` と `media` の両方があるとき: 流れてくる最中は `media` の側が全部出ない。

ページを読み込み直すと、サーバー側の規則で作り直されるので、正しく音声・動画として表示される。

返事が終わったあとに走る `syncAfterResponse` (画面の吹き出しに、サーバーの記録の id などを写す処理) は、`images: entry.msg.images || local.images` の形で写す。サーバーの記録に画像が無いと、画面で作った壊れた画像がそのまま残る可能性がある。この場合、読み込み直すまで、壊れた画像と正しい音声が並んで表示されることになる (コードを読んだ推測で、画面では確かめていない)。

いまの組み込みのツールと Playbook で、ペルソナの発言に音声や動画の添付が付く経路は、読んだ範囲では見つからなかった。画像を作るツール (`builtin_data/tools/image_generator.py`) が付けるのは画像だけで、画像の場合は画面側とサーバー側の結果が同じになる。したがって、いま利用者に見える影響は確認できていない。アドオンがペルソナの発言に音声や動画を付ける場合に、上の表示の違いが出る。

## 揃え方の選択肢

1. **画面側の 2 か所を、サーバー側の規則に揃える。** 2 か所の丸写しを一つの関数にまとめ、`images` と `media` の両方を読み、種類で画像・音声・動画に振り分け、`uri` の三種類を読む。流れてくる最中から、読み込み直した後と同じ表示になる。
2. **サーバーが、流れてくるイベントにも整えた後の URL を載せる。** `say` と `streaming_complete` のイベントに、履歴と同じ `_classify_and_append` で作った `images` / `audios` / `videos` を載せ、画面側は URL を作らずにそれを使う。規則がサーバー側の一か所だけになる。イベントの形が変わるので、画面とサーバーを同時に更新する必要がある。
3. **今のまま残す。** 組み込みの経路では音声と動画が付かないので、見える影響は今は無い。アドオンが音声や動画を付けたときに、流れてくる最中だけ表示が違う状態が続く。

推奨は 2。規則を書いた場所が一つになり、今後サーバー側に種類が増えても画面側を直し忘れることがなくなる。変更の大きさを小さくしたい場合は 1 でも、表示の違いは解消する。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 画面側の 2 か所 (`streaming_complete` と `say` の処理) は同じ処理で、上に書いた三つの点でサーバー側と違う。
- サーバー側の `_classify_and_append` は、履歴の API とゲームのセッションログの API の両方で使われる。
- `say` イベントの `metadata` は `sea/runtime.py` で、Playbook の節の `metadata_key` が指す値をもとに作られる。
- `store_audio_bytes` と `store_video_bytes` は、`uri` だけを持ち `path` を持たない添付を作る。この二つを呼んでいる場所は、リポジトリの中に無かった。
- `syncAfterResponse` は、サーバーの記録の `images` が無いとき、画面の `images` を残す書き方になっている。

確かめていないこと:

- アドオン (`expansion_data/` の下) が、ペルソナの発言に音声や動画の添付を付けているか。
- 壊れた画像が実際の画面でどう見えるか (画面では動かしていない)。
- `syncAfterResponse` で、サーバーの記録と画面の吹き出しが実際に突き合わさるか。
