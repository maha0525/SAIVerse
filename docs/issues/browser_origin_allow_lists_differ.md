# 「どのページから来た操作なら受け付けるか」の一覧が 3 通りあり、画面の機能によって通る・通らないが変わる

**ステータス: 未着手** (2026-11-29 起票。全体監査 [構造監査レポート](../overview/architecture_health.md) §3.9 の A3)

## 何が食い違っているか

ブラウザは、バックエンドへ操作を送るとき、その操作を送ったページの出どころのアドレスを `Origin` という見出しに入れて送る。バックエンドは、知らないサイトのページから送られた操作を断るために、この `Origin` を「受け付けてよい出どころの一覧」と照らし合わせる。

この一覧を作る処理が、`api/owner_auth.py` の中に 3 通りある。

| 一覧を作る関数 | 使う場所 | 一覧に入るもの |
|---|---|---|
| `allowed_browser_origins` | HTTP の CORS (`main.py` の `CORSMiddleware`)。音声通話の WebSocket の `Origin` の検査 (`api/routes/voice_call.py` の `authorize_connection`) | 既定の画面のアドレス `http://localhost:3000` と `http://127.0.0.1:3000`。環境変数 `SAIVERSE_ALLOWED_ORIGINS` のうち、`http://` か `https://` で始まるもの |
| `_browser_origin_allowed` | `BrowserOriginMiddleware` (LAN に公開していないとき、状態を変える操作を検査する) | `allowed_browser_origins` の全部。それに加えて、この端末自身の Tailscale のアドレス (MagicDNS の `*.ts.net` の名前と Tailscale の IP)。それに加えて、操作の届け先 (`Host` の見出し) と同じ出どころ |
| `_origin_allowed` | `OwnerAuthMiddleware` (LAN に公開しているとき、合言葉の cookie で来た状態を変える操作を検査する) | `SAIVERSE_ALLOWED_ORIGINS` に書かれたものと完全に一致するもの。または、出どころのホスト名が `SAIVERSE_ALLOWED_ORIGINS` に書かれた値のどれかと一致するもの。既定の `localhost:3000` は入らない |

`allowed_browser_origins` の説明書きは、「HTTP の CORS と WebSocket の Origin 検査が同じ集合を見るための一箇所」と書いている。しかし HTTP の状態を変える操作の検査 (下の二つ) は、この一箇所とは別の一覧を使っている。

## 利用者やペルソナから見て、何が起きるか

コードから読める場面は次のとおり。どれも、画面で動かして確かめてはいない。

- **LAN に公開していて、`SAIVERSE_ALLOWED_ORIGINS` にホスト名だけ (例: `192.168.1.10`) を書いたとき。** 状態を変える HTTP の操作の検査 (`_origin_allowed`) はホスト名の一致で通す。しかし CORS と音声通話の検査 (`allowed_browser_origins`) は、`http://` で始まらない値を捨てるので、その出どころを知らない。画面からの操作が、CORS で止まる可能性がある。音声通話は `bad_origin` で断られる。
- **LAN に公開していて、SAIVerse を動かしている端末の上で `http://localhost:3000` から画面を開いたとき。** CORS と音声通話は既定で通すが、状態を変える HTTP の操作の検査は、`SAIVERSE_ALLOWED_ORIGINS` に `localhost` が書かれていなければ 403 で断る。
- **LAN に公開しておらず、この端末自身の Tailscale のアドレスから画面を開いたとき。** 状態を変える HTTP の操作は通るが、音声通話の WebSocket の検査は Tailscale のアドレスを知らないので、`bad_origin` で断る可能性がある。音声通話の画面 (`frontend/src/components/VoiceCallModal.tsx`) は、Next.js を通さずにバックエンドのポート 8000 へ直接つなぐ。この構成で Tailscale から 8000 番に届くかは確かめていない。

3 通りのうち、`_browser_origin_allowed` にだけある「操作の届け先と同じ出どころなら通す」規則は、安全の面から別に確かめる必要がある。その内容は、公開のリポジトリには書かず、オーナーへの報告に分けて書いた (2026-11-29)。同じ日に、LAN に公開していない起動では `AllowedHostMiddleware` が `Host` を決まった名前だけに限るようにした (受け付ける名前は [監査第二陣の intent](../intent/audit_second_batch_hardening.md) の「ブラウザから来た操作は、SAIVerse の画面から来たものだけを受け付ける」)。この規則は残してあり、`Host` が限られた後は、受け付ける名前で開いたバックエンド自身のページ (FastAPI の `/docs` など) からの操作だけを通す。

## 揃え方の選択肢

1. **一覧を作る関数を一つにし、三つの検査が全部それを使う。** その関数に、既定の画面のアドレス、`SAIVERSE_ALLOWED_ORIGINS` (ホスト名だけの値の扱いを一つに決める)、この端末自身の Tailscale のアドレスを入れる。「届け先と同じ出どころ」の規則を残すかは、上の安全の確認の結果で決める。利用者から見ると、ある出どころで画面の一部だけが動かない、ということが無くなる。
2. **LAN に公開しているときと、していないときで、一覧を分けたままにし、それぞれの中で HTTP と WebSocket を揃える。** 利用者から見ると、同じ公開のしかたの中では、画面の機能によって通る・通らないが変わらなくなる。
3. **今のままにする。**

書き手の推奨は 1 である。`allowed_browser_origins` の説明書きは、すでに「一箇所」であることを目指して書かれていて、HTTP の状態を変える操作の検査だけがその外に残っている。どれを一覧に入れるかは、安全に関わる決まりなので、オーナーが決める。

## 確かめたこと・確かめていないこと

確かめたこと (コードを読んだ):

- 3 つの関数が作る一覧と、それを使う場所は、上の表のとおり。
- `main.py` は、LAN に公開するとき (待ち受けのアドレスがループバック以外のとき) に `OwnerAuthMiddleware` を入れ、そうでないときに `BrowserOriginMiddleware` を入れる。LAN に公開するときは、`SAIVERSE_OWNER_TOKEN` と `SAIVERSE_ALLOWED_ORIGINS` の両方が要る。
- 音声通話の `authorize_connection` は、`Origin` が無い接続を通し、ある接続は `allowed_browser_origins` とだけ照らし合わせる。

確かめていないこと:

- 上の三つの場面を、実際のブラウザで動かしたときの結果。
- 画面が、LAN に公開しているときに、cookie で操作を送るのか、`Authorization` の見出しで合言葉を送るのか (合言葉の見出しで来た操作は、`OwnerAuthMiddleware` が `Origin` を見ないので、上の二つ目の場面は起きない)。
- 関連する既存の issue は [api_state_changing_routes_have_no_origin_check.md](api_state_changing_routes_have_no_origin_check.md) と [untrusted_lan_usage.md](untrusted_lan_usage.md)。
