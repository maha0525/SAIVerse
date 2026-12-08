# Intent: 監査第二陣 — 共通境界の hardening

**ステータス**: 完了（2026-08-17 — 残っていた運用側作業 = 公式レジストリ署名対応を実施し、カタログ表示をまはーが実機確認）

## 目的

2026-07-12〜15の一次監査で見つかった個別findingを、入口ごとの継ぎ当てではなく共通境界へ集約して閉じる。Discordは導線ごとの再設計候補であるため対象外とする。

## まはー承認済みの判断

1. LAN利用は残す。既定はloopback、明示LAN modeでは単一owner認証を必須にする。
2. 任意absolute pathは禁止し、SAIVerse管理rootとユーザーが明示登録した外部mountだけを許可する。
3. 暗黙paid fallbackは禁止する。将来はmodel単位の任意fallback chainを実装するが、今回はprocess-global paid固定を止める安全化を先行する。詳細は `model_provider_management.md` の将来Phaseを基準仕様とする。
4. 未署名third-party Addonは明示警告・確認付きで許可を残す。公式catalogはHTTPS、full object ID、署名を必須とする。

## 不変条件

### 実行能力の入口は一つ

text spell、pre-spell、realtime spell、Playbook node/finalizer、native/MCP tool、Addon actionは同じ中央認可を通す。実効権限は呼出元権限と呼出先要求権限の積集合で、Playbookや一部wrapperを経由して昇格しない。

### user utteranceのdurabilityはPulseより先

ユーザー原文をdurable storageへ確定しなければ、LLM・tool・課金・外部副作用を開始しない。`client_message_id`はcommand全体のidempotency keyとし、同一keyの再送は副作用を再実行しない。

### 外部mutatorを推測で再実行しない

自動retryは出力前のread-only/idempotent操作だけに限定する。streaming開始後、投稿・device操作・file生成など適用成否不明の状態では再実行しない。

### secretはwrite-only

password、OAuth access/refresh token、provider credentialのAPI応答はmaskと`is_set`に限定する。credentialを任意endpointと組み合わせず、provider recordと接続先policyへ紐づける。

### ブラウザから来た操作は、SAIVerse の画面から来たものだけを受け付ける

LAN に公開する起動 (待ち受けのアドレスがループバック以外) では、すべてのリクエストに、合言葉 (`SAIVERSE_OWNER_TOKEN` に設定した値。ログインの画面では「Owner token」) か、ログイン後の cookie が要る (`OwnerAuthMiddleware`)。LAN に公開していない既定の起動では、合言葉が要らない代わりに、`api/owner_auth.py` の二つのミドルウェアが入る (どちらの構成にするかは、`main.py` の起動の設定に応じて `add_request_guard_middleware` で切り替える)。

- `AllowedHostMiddleware`: `Host` が決まった名前のどれでもないリクエストは、メソッドを問わず断られる (HTTP は 400 と `{"detail": "Request host is not allowed"}`、WebSocket は接続を受け付けずに閉じる)。ポートは問わず、ホスト名を大文字小文字を区別せずに比べる。`Host` が無い・空・形が壊れているリクエストと、`Host` ヘッダーが二つ以上あるリクエストも断られる。受け付ける名前の一覧は、リクエストのたびに集め直す (`allowed_request_host_names` が返すものと同じ):
  - `localhost`、`127.0.0.1`、`::1`。
  - `SAIVERSE_ALLOWED_ORIGINS` に書いた値のホスト名 (URL の形と、ホスト名だけの形の両方)。受け付ける名前を足すときは、この環境変数に書く。
  - この端末自身の Tailscale の名前と IP (`_self_tailscale_identity`)。
  - `main.py` の待ち受けのホスト (`listen_host`)。

  `X-Forwarded-Host` ヘッダーがあって空でないときは、その値 (カンマ区切りなら全部) も、同じ受け付ける名前の一覧で確かめる。画面のサーバー (Next.js) は `/api` をバックエンドへ中継するときに `Host` を中継先の名前へ置き換え、ブラウザが画面のサーバーへ送った `Host` を `X-Forwarded-Host` に入れて渡す。`Host` だけを確かめる形では、画面のポートを通ったリクエストにこの制限がかからない。Next.js の中継の設定 (`frontend/next.config.ts` の `rewrites`) を通るリクエストには、Next.js がこのヘッダーを付ける (呼び出し元が自分で付けた値は上書きされる)。Route Handler (`frontend/src/app/api/` の下の `route.ts`) は fetch でリクエストを作り直すので、`frontend/src/lib/forwardedHost.ts` の `setForwardedHost` でこのヘッダーを付ける (バックエンドへつなぐ Route Handler が全部これを呼んでいることは、`frontend/scripts/test-forwarded-host.cjs` で確かめている)。確かめる対象は、ブラウザが実際につないだ名前 (画面のサーバーが受け取った `Host`) である。呼び出し元が画面のサーバーへ `X-Forwarded-Host` として書いてきた値は、その名前を表していないので、画面のサーバーの側で捨てて置き換える。`X-Forwarded-Host` が無いリクエスト (ローカルの CLI やスクリプトからバックエンドへの直接の呼び出し) は、`Host` だけで決まる。

  この端末自身の Tailscale の名前と IP は、`tailscale` コマンドを呼んで調べる (60 秒のキャッシュつき)。ほかの名前で決まらなかったときだけ調べ、ほかのリクエストの処理を待たせないように別のスレッドで呼ぶ。調べ直しは一度に一つだけで、その間に来たリクエストは前の値で決まる。
- `BrowserOriginMiddleware`: 状態を変える操作 (GET/HEAD/OPTIONS 以外) の `Origin` (無ければ `Sec-Fetch-Site` と `Referer`) を確かめる。リクエスト自身の `Host` と同じ origin を許す規則 (FastAPI の `/docs` のため) は、`Host` が上の名前に限られていることを前提にしている。

`AllowedHostMiddleware` は `BrowserOriginMiddleware` と CORS より外側に置いてあり、最初に実行される。`BaseHTTPMiddleware` は WebSocket をそのまま通すので、`AllowedHostMiddleware` は WebSocket も扱える ASGI (Python の Web サーバーとアプリの間の規格) の形式で書いてある。

### world backup / restore / updateの基準仕様は一つ

world snapshot、restore、update前復元点は共通engineへ集約する。restoreは停止状態だけで実行し、全archive/DB検証、staging、swap、rollbackを一単位にする。

### ペルソナ `memory.db` 個別backupは統合対象外

`sai_memory.backup`による各ペルソナのrdiff/simple backupは、world snapshotとは目的・retention・復元粒度が異なる独立安全網として維持する。

- 稼働DB: `~/.saiverse/personas/<persona_id>/memory.db`
- 個別backup: `~/.saiverse/backups/saimemory_rdiff/<persona_id>` または `saimemory_simple/<persona_id>`
- world snapshotは稼働中の `memory.db` をworld世代の一部として含むが、既存 `backups/` tree自体は再帰包含しない。
- world経路の一本化は、個別backupの起動時実行、rdiff履歴、simple世代、persona単位restore導線を削除・上書きしない。

### version不整合・chain欠落はfail closed

upgrade registry import失敗、handler遷移graphの欠損、未来version、変換不能dataは起動失敗とする。City移動はprotocol互換rangeが設計されるまで完全一致versionだけを受理する。cross-DB副作用は実行記録テーブル (execution_ledger) で再実行しても安全 (冪等) にする。

## 実装結果

- Tool / Playbook / Addon actionは共通の実行時authorization wrapperを通り、実行直前にもAddon有効状態・Aspect spell権限・allowlistを再検査する。
- user utteranceはPulse/LLM/toolより先に永続化し、同じ `client_message_id` の再送は同じuser rowへ収束する。
- streaming出力開始後および結果不明の外部mutatorは自動retryしない。routerの例外文字列ベースfree→paid切替とprocess-global paid固定は撤去した。
- LAN公開時はowner token、許可Origin、HttpOnly session cookieを必須化した。secret API応答はmask＋`is_set`、file pathはmanaged root、uploadはhard limitを共通境界にした。
- world snapshot format v2は全memberのSHA-256/size manifest、CRC、必須main DB、全SQLite `integrity_check`を事前検査し、staging treeをrollback可能にswapする。`backups/`は保存・復元対象外なので、persona別rdiff/simple世代は維持される。
- main DBにはmutation前 `pre_upgrade` 世代、独立retention、検証済み世代だけの列挙、停止状態専用restore CLIを追加した。
- updaterは全入口を `scripts/update_engine.py` へ集約し、clean Git fast-forward、更新前world snapshot、phase fail-stop、同一argv/City/DB identityでの再起動、health確認、失敗時code rollbackを共通contractにした。未知processをport番号だけで終了しない。
- upgrade handler registry/chain/versionはfail-closed、external memory通知はidempotent、City移動APIは完全一致versionを要求する。

## 将来のmodel fallback

モデルごとに、順序付きの任意fallback chainを設定できるようにする。free→paidだけでなく、軽量modelや別providerを指定可能にする。typed failure分類、budget/cooldown、循環・存在検証を持ち、出力またはtool副作用開始後はfallbackしない。今回は新規実装せず、`model_provider_management.md`に設計を残す。

## 運用側に残る必須作業

公式Addon catalogの署名検証境界は実装済みだが、公開者の秘密鍵をrepository内で生成・保有してはならない。公式registry運用側でEd25519鍵を生成し、署名済みenvelopeをpublishし、raw public keyを `SAIVERSE_ADDON_REGISTRY_PUBLIC_KEY` として配布するまで、公式catalogは意図的にfail-closedとなる。

**→ 2026-08-17 完了。** Ed25519鍵を生成し (秘密鍵はrepository外でメンテナ保管、key_id=`7f840ff5961afbd1`)、`saiverse-addon-registry` に署名スクリプト (`sign_registry.py`) と署名済みenvelope形式の `registry.json` をpublishした。公開鍵は本体 `saiverse/addon_registry.py` の `DEFAULT_REGISTRY_PUBLIC_KEY` に焼き込み (エンドユーザーのenv設定は不要、`SAIVERSE_ADDON_REGISTRY_PUBLIC_KEY` はセルフホスト用の上書き手段として残存)。鍵ローテーションは新しい鍵で署名し直して焼き込み公開鍵を差し替えたリリースを出せばよい。

旧ZIP overlay updaterは、旧release manifestなしでは「退役tracked file」と「ユーザーが追加した未知file」を安全に区別できないため廃止した。非Git配布を再導入する場合は、署名済みrelease manifestとprotected rootsを持つstaging/mirror swapとして設計する。

## 自動検証

- `pytest tests --ignore=tests/test_avatar_pipeline.py -q`: **2419 passed / 34 subtests passed**。
- `test_avatar_pipeline.py` 118件は、監査対象外の外部 `expansion_data/saiverse-stackchan-addon/avatar_pipeline.py` からテスト前提の `get_addon_storage_path` が消えている既存不整合のため別管理とする。第二陣で変更したコードの失敗ではない。
- Python変更対象の `ruff check`: pass。
- frontend `tsc --noEmit`: pass。ESLintは0 errors（既存warnings 243）。
- `scripts/gen_reference_docs.py --check`: pass。`git diff --check`: pass。
- 全体回帰中に発見したテスト側の `SAIVERSE_HOME` 復元漏れ3箇所と、閉じたevent loopを再利用する順序依存も修正した。

## 経緯: LAN に公開していない起動で Host を限った (2026-11-29)

`BrowserOriginMiddleware` (2026-11-15) では、リクエスト自身の `Host` と同じ origin が許されていたが、バックエンドの側で `Host` を確かめていなかった。そのため、LAN に公開していない起動に `AllowedHostMiddleware` を足し、受け付ける `Host` を上の名前だけに限った。LAN に公開する起動では、合言葉か cookie が要り、状態を変える操作の `Origin` は `SAIVERSE_ALLOWED_ORIGINS` とだけ照らし合わされる (`Host` と同じ origin を許す規則が無い) ので、変えていない。

2026-11-30: 上の検査を `X-Forwarded-Host` にも広げた。画面のサーバーは既定ですべてのアドレスで待ち受け、バックエンドへの中継で `Host` を置き換える。`Host` ヘッダーだけを確かめる形では、バックエンドへ直接届いたリクエストにしか制限がかかっていなかった (本番と切り離したテスト用の環境で確かめた)。この変更で、受け付ける名前に入っていない名前 (LAN の IP や PC の名前) で画面を開いている場合は、API が 400 で断られる。その名前を `SAIVERSE_ALLOWED_ORIGINS` に書けば通る。そういう開き方では、ブラウザからの状態を変える操作は、この変更の前から `Origin` の検査で断られていた。ブラウザ以外 (`Origin` を付けないスクリプトや機器) が画面のポートを通して API を呼ぶ使い方は、この変更で初めて断られる。

## 経緯: 監査第二陣・共通境界hardening (2026-08-04 in_flight 記録テーブルより移送)

> 記録テーブルの形式の再設計 (次アクション欄=前向きのみ) に伴い、それまで記録テーブルのセルに積もっていた経緯の全文をここへ移した。時系列の生の堆積であり、整理はしていない。

Discordを除く第二陣を実装。
中央実行時認可、user command durability/idempotency、外部retry commit point、LAN owner認証、secret/path/upload/provider境界、world snapshot/restore/updaterの基準仕様化、upgrade chain/City versionを回帰固定。
**自動回帰2419件+subtest 34件成功、ruff/tsc/生成doc整合も通過**。
監査対象外の外部Stack-chan addonは現実装と旧avatar test 118件が不整合。
残る外部作業は公式Addon registryのEd25519鍵生成・署名済みenvelope publish・public key配布。
非Git updaterは署名済みrelease manifest設計までfail-closed
