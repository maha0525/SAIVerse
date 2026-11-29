# Memopedia のページを作るジョブだけ、どのペルソナのジョブかを覚えていない

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の A1)

## 何が食い違っているか

画面から始める時間のかかる処理 (Chronicle の生成、Sluice の採取、Memopedia のページの生成、ログからの Memopedia の組み立て、各種の取り込み、埋め込みの作り直し) は、どれも、処理の進み具合を API の中の辞書に持ち、画面はそれを読みに来る。この辞書の作りが、`api/routes/people/` の中でファイルごとに書かれている。

ジョブの id ごとに状態の文字列 (`"pending"`、`"running"` など) を持つ作りは、三つある。

- `api/routes/people/arasuji.py` の `_generation_jobs` (Chronicle の生成と補修)
- `api/routes/people/sluice.py` の `_capture_jobs` (Sluice の採取)
- `api/routes/people/memopedia.py` の `_memopedia_jobs` (Memopedia のページの生成と、ログからの組み立て)

前の二つと Memopedia の作りには、次の違いがある。

1. **ジョブに、どのペルソナのものかを書かない。** Chronicle と Sluice のジョブは `"persona_id"` を持つ。Memopedia のジョブを作る `generate_memopedia_page` と、ログから組み立てるほうの関数は、`"job_id"`、`"status"`、`"progress"` などを書くが、`"persona_id"` を書かない。
2. **状態を読む API が、URL のペルソナとジョブの持ち主を照らし合わせない。** Chronicle の状態の API (`arasuji.py`) と Sluice の状態の API (`sluice.py`) は、`job.get("persona_id") != persona_id` なら「ジョブが無い」として返す。Memopedia の状態の API `get_memopedia_generation_status` (`GET /{persona_id}/memopedia/generate/{job_id}`) は、ジョブの id だけで探して返す。
3. **同じペルソナでジョブが走っている間に、もう一つ始めるのを断らない。** Sluice には `_has_running_job` があり、走っているジョブがあれば新しく始めない。Memopedia の二つの開始の API には、この確かめが無い。
4. **ジョブの存在の確かめ方が違う。** Memopedia の二つの開始の API は、ペルソナのフォルダが `get_personas_dir() / persona_id` にあるかだけを見る。ほかの多くの API が使う `ensure_persona_exists` (`api/routes/people/utils.py`) は通らない。これは [A4 の issue](persona_existence_check_differs_by_screen.md) にまとめて書いた。

監査の表が挙げていた「まだ終わっていないとみなす状態の集合が、`arasuji.py` は 4 つ、`sluice.py` は 3 つ」という違いは、動きの違いにはなっていない。`arasuji.py` の集合 `_ACTIVE_JOB_STATUSES` にだけある `"started"` は、ジョブの辞書に書かれることが無い。`"started"` は、ジョブを始めた API の返事 (`{"job_id": ..., "status": "started"}`) に使われるだけで、辞書の `"status"` は `"pending"` から始まり、`"running"`、`"completed"`、`"failed"`、`"cancelled"`、`"cancelling"` のどれかになる。

ペルソナの id ごとに `"running"` の真偽を持つ作り (`import_chatlog.py`、`import_claude.py`、`import_muse.py`、`native_export_import.py`、`reembed.py`) は、一つのペルソナにつき状態を一つしか持たない形で、上の三つとは作りが違う。この違いは、今回は issue にしていない。

## 利用者やペルソナから見て、何が起きるか

- 画面で、同じペルソナの Memopedia のページの生成を、終わる前にもう一度始めると、二つのジョブが同時に走る。二つとも LLM を呼ぶので、料金は二回分かかる。同じ言葉について二つのページが作られるか、片方がもう片方を上書きするかは、確かめていない。画面の側で二度目の開始を止めているかも、確かめていない。
- 状態を読む API がペルソナを照らし合わせないことは、画面の普段の使い方では表に出ない。画面は自分が始めたジョブの id で読みに来るからである。
- ジョブが終わっても辞書から消えないことは、Chronicle と Sluice と同じである ([generation_job_stores_shared_quirks.md](generation_job_stores_shared_quirks.md) の癖 1)。

## 揃え方の選択肢

1. **Memopedia のジョブを、Chronicle と Sluice の作りに揃える。** ジョブに `"persona_id"` を書き、状態の API で照らし合わせ、同じペルソナで走っているジョブがあれば新しく始めない。利用者から見ると、Memopedia の生成を二重に始めたとき、二度目が断られるようになる。
2. **三つのジョブの辞書を、一つの共通の作り (ジョブを作る・更新する・読む・走っているかを調べる関数) にまとめる。** 終わったジョブの掃除 (上の癖 1) も、そこで一度だけ書ける。
3. **今のままにする。**

書き手の推奨は 2 である。[generation_job_stores_shared_quirks.md](generation_job_stores_shared_quirks.md) は、Chronicle と Sluice の二つについて「片方だけ直すと割れる」と書いており、Memopedia が三つ目として同じ問題を持っている。三つを一つにまとめれば、1 の直しもその中で済む。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- Memopedia の二つのジョブの作成で書かれるキーと、`get_memopedia_generation_status` の動きは、上に書いたとおり。
- `arasuji.py` で `"status"` に書かれる値の中に `"started"` は無い (`_update_job` と作成時の辞書をすべて見た)。
- Sluice の `_has_running_job` は、`"pending"`、`"running"`、`"cancelling"` のジョブがあれば True を返す。

確かめていないこと:

- 画面 (Memopedia の生成の画面) が、走っている間に開始のボタンを押せないようにしているか。
- 二つの Memopedia の生成が同時に走ったとき、記憶のデータベースに何が書かれるか。書き込みは `_adapter_db_lock` (そのペルソナの記憶のデータベースのロック) を通る、とコードからは読めるが、二つのジョブが同じ言葉のページを両方作るかは見ていない。
- `api/routes/addon_catalog.py` の `_running_ops` と `_last_results` は、アドオンの操作の状態で、ペルソナのジョブではないので、今回は比べていない。
